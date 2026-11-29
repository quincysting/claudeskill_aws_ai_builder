"""Tests for msk_config_lint.py: unit tests on fakes, the CLI end to end as a subprocess on fixtures, and the live
read path against moto's MSK (skipped without moto). Run: python -m pytest -q test_msk_config_lint.py"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile

import pytest

import msk_config_lint as m

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "msk_config_lint.py")
FIX = os.path.join(HERE, "fixtures", "msk_config_lint")

# The console's "Create configuration" template for Standard brokers (the 3-AZ defaults).
STANDARD_TEMPLATE = """auto.create.topics.enable=false
default.replication.factor=3
min.insync.replicas=2
num.io.threads=8
num.network.threads=5
num.partitions=1
num.replica.fetchers=2
replica.lag.time.max.ms=30000
socket.receive.buffer.bytes=102400
socket.request.max.bytes=104857600
socket.send.buffer.bytes=102400
unclean.leader.election.enable=false
"""


def cluster_doc(brokers=2, subnets=2, unauth=True, client_broker="PLAINTEXT", in_cluster=True,
                iam=False, instance="kafka.m8g.large", logs=False, public="DISABLED", storage="LOCAL"):
    return {"ClusterInfo": {"ClusterName": "example-cluster", "ClusterType": "PROVISIONED", "Provisioned": {
        "NumberOfBrokerNodes": brokers, "StorageMode": storage,
        "BrokerNodeGroupInfo": {"InstanceType": instance, "ClientSubnets": [f"subnet-{i}" for i in range(subnets)],
                                "ConnectivityInfo": {"PublicAccess": {"Type": public}}},
        "ClientAuthentication": {"Sasl": {"Iam": {"Enabled": iam}, "Scram": {"Enabled": False}},
                                 "Tls": {"Enabled": False}, "Unauthenticated": {"Enabled": unauth}},
        "EncryptionInfo": {"EncryptionInTransit": {"ClientBroker": client_broker, "InCluster": in_cluster}},
        "LoggingInfo": {"BrokerLogs": {"CloudWatchLogs": {"Enabled": logs}, "S3": {"Enabled": False}}}}}}


def kinds(findings):
    return {(f.severity, f.check) for f in findings}


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = m.main(argv)
    return code, out.getvalue(), err.getvalue()


def test_template_plus_auto_create_on_two_brokers():
    two = m.load_cluster(cluster_doc())
    naive = STANDARD_TEMPLATE.replace("auto.create.topics.enable=false", "auto.create.topics.enable=true")
    got = kinds(m.lint(naive, two))
    assert {("HIGH", "durability.rf_exceeds_brokers"), ("HIGH", "durability.isr_blocks_writes"),
            ("HIGH", "topics.auto_create"), ("HIGH", "security.unauthenticated"), ("HIGH", "security.plaintext"),
            ("WARN", "availability.two_az"), ("WARN", "ops.no_broker_logs"), ("INFO", "topics.single_partition")} <= got
    fixed = naive.replace("default.replication.factor=3", "default.replication.factor=2") \
                 .replace("min.insync.replicas=2", "min.insync.replicas=1")
    got = kinds(m.lint(fixed, two))
    assert not {c for s, c in got if c.startswith("durability.")}               # 2 brokers: RF 2, ISR 1 is consistent
    assert ("HIGH", "topics.auto_create") in got                                # still open: unauthenticated cluster


def test_msk_defaults_follow_az_count():
    # No custom config: MSK uses RF 2 / ISR 1 on 2 AZs and RF 3 / ISR 2 on 3 AZs, both consistent. Its
    # unclean.leader.election.enable default is true without tiered storage, so that is the only durability note.
    for c in (m.Cluster(2, 2), m.Cluster(3, 3)):
        assert {f.check for f in m.lint(None, c) if f.check.startswith("durability.")} == {"durability.unclean_election"}
    for c in (m.Cluster(3, 3, tiered=True), m.Cluster(3, 3, express=True)):
        assert not [f for f in m.lint(None, c) if f.check.startswith("durability.")]
    assert not [f for f in m.lint("unclean.leader.election.enable=false", m.Cluster(2, 2))
                if f.check.startswith("durability.")]
    assert m.load_cluster(cluster_doc(storage="TIERED")).tiered and not m.load_cluster(cluster_doc()).tiered
    # A 3-AZ template copied onto a 2-broker cluster is what breaks
    assert ("HIGH", "durability.rf_exceeds_brokers") in kinds(m.lint("default.replication.factor=3", m.Cluster(2, 2)))
    got = kinds(m.lint("default.replication.factor=2\nmin.insync.replicas=2", m.Cluster(6, 3)))
    assert {("WARN", "durability.low_rf"), ("HIGH", "durability.isr_blocks_writes")} <= got
    assert ("HIGH", "durability.single_copy") in kinds(m.lint("default.replication.factor=1\nmin.insync.replicas=1",
                                                              m.Cluster(3, 3)))
    assert ("HIGH", "durability.rf_exceeds_brokers") in kinds(m.lint("offsets.topic.replication.factor=3", m.Cluster(2, 2)))
    assert ("INFO", "cluster.unknown_size") in kinds(m.lint("num.partitions=3", m.Cluster(None, None)))


def test_parsing_types_and_typos():
    text = "# comment\n! also\nauto.create.topics.enable=yes\nnum.partitions=three\nauto.create.topic.enable=true\n" \
           "unclean.leader.election.enable=true\nnum.partitions=6\nnot a property\n=x\n"
    props, issues = m.parse_properties(text)
    assert props["num.partitions"] == "6"                                        # last value wins
    got = kinds(issues + m.check_types(props))
    assert {("HIGH", "props.syntax"), ("WARN", "props.duplicate"), ("HIGH", "props.bad_value"),
            ("WARN", "props.typo")} <= got
    typo = [f for f in m.check_types(props) if f.check == "props.typo"][0]
    assert "auto.create.topics.enable" in typo.message
    assert ("WARN", "durability.unclean_election") in kinds(m.lint(text, m.Cluster(3, 3)))
    assert m.check_types({"compression.type": "zstd", "my.custom.thing": "1"}) == []   # unknown but not a near-typo


def test_cluster_security_variants():
    secure = m.load_cluster(cluster_doc(brokers=3, subnets=3, unauth=False, client_broker="TLS", iam=True, logs=True))
    assert m.check_cluster(secure) == [] and secure.authenticated
    mixed = m.load_cluster(cluster_doc(unauth=False, client_broker="TLS_PLAINTEXT", in_cluster=False, iam=True))
    assert {("WARN", "security.plaintext_allowed"), ("HIGH", "security.no_incluster_tls")} <= kinds(m.check_cluster(mixed))
    doc = cluster_doc(brokers=3, subnets=3, unauth=False, client_broker="TLS")
    doc["ClusterInfo"]["Provisioned"]["ClientAuthentication"]["Sasl"]["Scram"]["Enabled"] = True
    scram = m.load_cluster(doc)
    assert scram.acl_auth and ("WARN", "acl.default_allow") in kinds(m.lint(None, scram))   # MSK default true
    assert ("WARN", "acl.default_allow") not in kinds(m.lint(None, secure))      # IAM-only: ACLs not used
    assert ("WARN", "durability.unclean_election") in kinds(m.lint(None, secure))  # MSK default on LOCAL storage
    assert ("WARN", "acl.default_allow") not in kinds(m.lint("allow.everyone.if.no.acl.found=false", scram))
    assert ("WARN", "topics.auto_create") in kinds(m.lint("auto.create.topics.enable=true", scram))
    express = m.load_cluster(cluster_doc(brokers=3, subnets=3, instance="express.m7g.large"))
    assert ("WARN", "props.express_read_only") in kinds(m.lint("min.insync.replicas=1", express))
    v1 = cluster_doc()["ClusterInfo"]["Provisioned"]                              # describe-cluster (v1) shape
    assert m.load_cluster({"ClusterInfo": v1}).brokers == 2
    for bad in ({"ClusterInfo": {"ClusterType": "SERVERLESS"}}, {"ClusterInfo": {"State": "ACTIVE"}}, {"ClusterInfo": []}):
        try:
            m.load_cluster(bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_review_round_parsing_and_auth():
    # Java .properties: ':' and whitespace separators, escaped keys, line continuations
    props, issues = m.parse_properties("auto.create.topics.enable:true\nunclean.leader.election.enable  true\n"
                                       "default.replication.factor=\\\n    3\nlog.retention.hours = 168\n")
    assert issues == [] and props == {"auto.create.topics.enable": "true", "unclean.leader.election.enable": "true",
                                      "default.replication.factor": "3", "log.retention.hours": "168"}
    props, _ = m.parse_properties("# see C:\\\nunclean.leader.election.enable=true\n")   # comments never continue
    assert props == {"unclean.leader.election.enable": "true"}
    v37 = m.Cluster(3, 3, kafka_version="3.7.x.kraft")
    assert m.check_types({"log.message.format.version": "3.5"}, v37) == []         # still honoured on 3.x
    assert ("WARN", "props.not_applicable") in kinds(m.check_types({"zookeeper.connection.timeout.ms": "1"}, v37))
    assert ("WARN", "props.not_applicable") in kinds(m.check_types({"log.message.format.version": "3.5"},
                                                                   m.Cluster(2, 2, kafka_version="4.2.x.kraft")))
    assert kinds(m.check_types({"num.partitions": "1_0"})) == {("HIGH", "props.bad_value")}     # Python int() would accept
    hint = m.check_types({"auto.create.topics.enable": "true # on"})[0].message
    assert "inline comments" in hint
    assert m.check_types({"replica.fetch.min.bytes": "1"}) == []               # real key, not a typo of ...max...
    assert ("WARN", "props.not_applicable") in kinds(m.check_types({"zookeeper.session.timeout.ms": "18000"},
                                                                   m.Cluster(2, 2, kafka_version="4.2.x.kraft")))
    # auth described only under multi-VPC connectivity still counts
    doc = cluster_doc(brokers=3, subnets=3, unauth=False, client_broker="TLS")
    prov = doc["ClusterInfo"]["Provisioned"]
    prov["BrokerNodeGroupInfo"]["ConnectivityInfo"]["VpcConnectivity"] = {
        "ClientAuthentication": {"Sasl": {"Scram": {"Enabled": True}}}}
    vpc_only = m.load_cluster(doc)
    assert vpc_only.acl_auth and not vpc_only.unauthenticated
    # no auth block at all, or a plaintext listener, means unauthenticated
    del prov["ClientAuthentication"], prov["BrokerNodeGroupInfo"]["ConnectivityInfo"]["VpcConnectivity"]
    assert m.load_cluster(doc).unauthenticated
    tls_plain = m.load_cluster(cluster_doc(unauth=False, client_broker="TLS_PLAINTEXT", iam=True))
    assert tls_plain.unauthenticated
    # public access is reported on its own; worse with default-allow ACLs
    pub = cluster_doc(brokers=3, subnets=3, unauth=False, client_broker="TLS", public="SERVICE_PROVIDED_EIPS", logs=True)
    pub["ClusterInfo"]["Provisioned"]["ClientAuthentication"]["Sasl"]["Scram"]["Enabled"] = True
    got = kinds(m.lint(None, m.load_cluster(pub)))
    assert {("WARN", "security.public_access"), ("HIGH", "acl.default_allow")} <= got
    # Express: MSK fixes RF 3 / min ISR 2 even on a 2-subnet layout
    assert m.msk_defaults(2, express=True)["default.replication.factor"] == "3"
    # weak ISR with RF 3; config named in the cluster JSON but not supplied
    assert ("WARN", "durability.weak_isr") in kinds(m.lint("min.insync.replicas=1", m.Cluster(3, 3)))
    named = m.Cluster(2, 2, config_arn="arn:aws:kafka:us-east-1:1:configuration/cfg/x", config_revision=1)
    got = kinds(m.lint(None, named))
    assert ("WARN", "config.not_supplied") in got and not {c for _, c in got if c.startswith(("durability.", "topics."))}


def test_cli_and_exit_codes():
    with tempfile.TemporaryDirectory() as d:
        p = lambda n: os.path.join(d, n)  # noqa: E731
        with open(p("cfg.properties"), "w", encoding="utf-16") as fh:            # PowerShell 5.1 `>` output
            fh.write("auto.create.topics.enable=true\ndefault.replication.factor=2\nmin.insync.replicas=1\n")
        with open(p("cluster.json"), "w") as fh:
            json.dump(cluster_doc(brokers=3, subnets=3, unauth=False, client_broker="TLS", iam=True, logs=True), fh)
        code, out, _ = run_cli(["--properties", p("cfg.properties"), "--cluster", p("cluster.json"), "--json"])
        assert code == 0 and {f["check"] for f in json.loads(out)} == {"topics.auto_create", "durability.low_rf",
                                                                      "durability.unclean_election",
                                                                      "scope.cluster_defaults"}
        import base64                                                         # wrong file: the raw ServerProperties blob
        with open(p("blob.txt"), "w") as fh:
            fh.write(base64.b64encode(b"auto.create.topics.enable=true\nunclean.leader.election.enable=true\n").decode())
        code, _, err = run_cli(["--properties", p("blob.txt"), "--brokers", "3"])
        assert code == 2 and "base64" in err
        try:
            run_cli(["--properties", p("cfg.properties"), "--brokers", "0"])
            raise AssertionError("--brokers 0 accepted")
        except SystemExit as exc:
            assert exc.code == 2
        assert run_cli(["--azs", "3", "--brokers", "3"])[0] == 0              # sizes alone are enough to run
        assert run_cli(["--properties", p("cfg.properties"), "--cluster", p("cluster.json"), "--fail-on", "WARN"])[0] == 1
        assert run_cli(["--properties", p("cfg.properties"), "--brokers", "1"])[0] == 1   # RF 2 > 1 broker
        with open(p("bad.json"), "w") as fh:
            fh.write("{nope")
        assert run_cli(["--cluster", p("bad.json")])[0] == 2
        assert run_cli(["--properties", p("missing")])[0] == 2
        assert run_cli([])[0] == 2
        assert run_cli(["--cluster-arn", "arn:x", "--cluster", p("cluster.json")])[0] == 2


def test_fetch_live_with_stub_session():
    calls = []

    class Client:
        def describe_cluster_v2(self, **kw):
            calls.append(("describe_cluster_v2", kw))
            doc = cluster_doc()
            doc["ClusterInfo"]["Provisioned"]["CurrentBrokerSoftwareInfo"] = {
                "ConfigurationArn": "arn:aws:kafka:us-east-1:1:configuration/cfg/x", "ConfigurationRevision": 2}
            return doc

        def describe_configuration_revision(self, **kw):
            calls.append(("describe_configuration_revision", kw))
            return {"ServerProperties": b"auto.create.topics.enable=true\ndefault.replication.factor=3\n"}

    class Session:
        region_name = "us-east-1"

        def client(self, name, region_name=None):
            return Client()

    text, doc = m.fetch_live("arn:cluster", None, session=Session())
    assert calls[1] == ("describe_configuration_revision", {"Arn": "arn:aws:kafka:us-east-1:1:configuration/cfg/x",
                                                            "Revision": 2})
    assert ("HIGH", "durability.rf_exceeds_brokers") in kinds(m.lint(text, m.load_cluster(doc)))


def test_after_change_cluster_regression():
    """2 brokers, unauthenticated plaintext, and a custom configuration with RF 2 / ISR 1 attached."""
    doc = cluster_doc()
    doc["ClusterInfo"]["Provisioned"]["CurrentBrokerSoftwareInfo"] = {
        "ConfigurationArn": "arn:aws:kafka:us-east-1:111122223333:configuration/example-config/x",
        "ConfigurationRevision": 1, "KafkaVersion": "4.2.x.kraft"}
    cluster = m.load_cluster(doc)
    assert (cluster.brokers, cluster.azs, cluster.unauthenticated, cluster.client_broker) == (2, 2, True, "PLAINTEXT")
    props = STANDARD_TEMPLATE.replace("auto.create.topics.enable=false", "auto.create.topics.enable=true")         .replace("default.replication.factor=3", "default.replication.factor=2")         .replace("min.insync.replicas=2", "min.insync.replicas=1")
    got = kinds(m.lint(props, cluster))
    assert ("HIGH", "topics.auto_create") in got and ("HIGH", "security.unauthenticated") in got
    assert not {c for s, c in got if c.startswith("durability.")}


# ---------------------------------------------------------------- end to end: the CLI as a subprocess, and moto

def _cli(*args):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=env, capture_output=True, text=True,
                          timeout=60)


def _fix(name):
    return os.path.join(FIX, name)


def test_e2e_secure_three_az_cluster_passes():
    r = _cli("--properties", _fix("three_az.properties"), "--cluster", _fix("cluster_three_az_iam.json"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "summary: 0 HIGH, 0 WARN" in r.stdout and "scope.cluster_defaults" in r.stdout


def test_e2e_template_on_two_brokers_fails():
    r = _cli("--properties", _fix("standard_template_auto_create.properties"),
             "--cluster", _fix("cluster_two_az_plaintext.json"), "--json")
    assert r.returncode == 1
    checks = {f["check"] for f in json.loads(r.stdout) if f["severity"] == "HIGH"}
    assert {"durability.rf_exceeds_brokers", "durability.isr_blocks_writes", "topics.auto_create",
            "security.unauthenticated", "security.plaintext"} <= checks


def test_brokers_without_azs_infers_two_azs():
    two_az_values = "default.replication.factor=2\nmin.insync.replicas=1\nunclean.leader.election.enable=false\n"
    for brokers in (2, 4):                    # not a multiple of 3, so 2 AZs and MSK's 2-AZ defaults (RF 2, ISR 1)
        assert not [f for f in m.lint(None, m.Cluster(brokers, None)) if f.severity == "HIGH"]
        assert not [f for f in m.lint(two_az_values, m.Cluster(brokers, None)) if f.severity == "HIGH"]
    assert ("HIGH", "durability.rf_exceeds_brokers") in kinds(m.lint(None, m.Cluster(2, 3)))  # stated 3 AZs: RF 3
    assert _cli("--brokers", "2").returncode == 0
    assert _cli("--properties", _fix("three_az.properties"), "--brokers", "2").returncode == 1  # RF 3 file still fails


def test_e2e_custom_configuration_not_supplied_exits_2(tmp_path):
    with open(_fix("cluster_three_az_iam.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    doc["ClusterInfo"]["Provisioned"]["CurrentBrokerSoftwareInfo"].update(
        ConfigurationArn="arn:aws:kafka:us-east-1:111122223333:configuration/custom/abc", ConfigurationRevision=4)
    path = tmp_path / "cluster.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    r = _cli("--cluster", str(path))
    assert r.returncode == 2 and "custom configuration attached" in r.stderr
    assert _cli("--cluster", str(path), "--properties", _fix("three_az.properties")).returncode == 0


def test_e2e_bad_inputs_exit_2():
    blob = _cli("--properties", _fix("server_properties_base64.txt"), "--brokers", "3")
    assert blob.returncode == 2 and "base64" in blob.stderr
    missing = _cli("--cluster", _fix("missing.json"))
    assert missing.returncode == 2 and missing.stdout == ""
    assert _cli().returncode == 2
    assert _cli("--brokers", "0").returncode == 2                       # argparse rejects it


def test_e2e_live_read_against_moto(monkeypatch):
    """moto 5.1 serves DescribeClusterV2 but not DescribeConfigurationRevision, and its cluster record carries
    a placeholder configuration ARN. The revision call is stubbed; the cluster comes from moto."""
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(name, value)
    with mock_aws():
        kafka = boto3.client("kafka", region_name="us-east-1")
        arn = kafka.create_cluster_v2(ClusterName="example-cluster", Provisioned={
            "BrokerNodeGroupInfo": {"InstanceType": "kafka.m7g.large", "ClientSubnets": ["subnet-a", "subnet-b"]},
            "KafkaVersion": "3.6.0", "NumberOfBrokerNodes": 2})["ClusterArn"]
        revisions = []

        class Session:
            region_name = "us-east-1"

            def client(self, name, region_name=None):
                real = boto3.client(name, region_name=region_name or self.region_name)

                class Kafka:
                    describe_cluster_v2 = staticmethod(real.describe_cluster_v2)

                    @staticmethod
                    def describe_configuration_revision(**kw):
                        revisions.append(kw)
                        with open(_fix("standard_template_auto_create.properties"), "rb") as fh:
                            return {"ServerProperties": fh.read()}
                return Kafka()

        text, doc = m.fetch_live(arn, "us-east-1", session=Session())
        cluster = m.load_cluster(doc)
        assert (cluster.brokers, cluster.azs, cluster.name) == (2, 2, "example-cluster")
        assert revisions and revisions[0]["Revision"] == 1
        got = kinds(m.lint(text, cluster))
        assert ("HIGH", "durability.rf_exceeds_brokers") in got and ("HIGH", "topics.auto_create") in got
