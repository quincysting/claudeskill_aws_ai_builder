#!/usr/bin/env python3
"""Lint an Amazon MSK provisioned cluster's configuration and security before you apply it.

Catches the mistakes that only show up later as failed topic creation or lost writes:
- default.replication.factor (or the offsets or transaction log RF) above the broker count. The console's
  Standard-broker template ships RF 3 and min ISR 2, which fails on a 2-AZ, 2-broker cluster as soon as
  auto.create.topics.enable=true creates a topic.
- min.insync.replicas >= the replicas a topic can have: acks=all producers stall during every rolling update.
- unclean.leader.election.enable=true. MSK's default is true on clusters without tiered storage and false with
  it; Express brokers fix it at false.
- auto-created topics, and default-allow ACLs (allow.everyone.if.no.acl.found) with SASL/SCRAM or mTLS.
- Java .properties mistakes: typos in property names (Kafka ignores unknown keys), duplicate keys, bad booleans
  or integers, keys KRaft or Kafka 4.x no longer reads, and wrong files (the base64 ServerProperties blob).
- Cluster security: unauthenticated or plaintext client access, no in-cluster TLS, public access, 2 AZs,
  broker logs off.

Functions: `parse_properties`, `load_cluster` (describe-cluster v1 or v2 JSON -> Cluster), `msk_defaults`,
`check_types`, `check_durability`, `check_topics_and_acls`, `check_cluster`, `lint` (all of them, sorted),
`fetch_live` (DescribeClusterV2 + DescribeConfigurationRevision, read-only).

Unspecified keys fall back to MSK's defaults: RF 2 / min ISR 1 on 2 AZs, RF 3 / min ISR 2 on 3 AZs, fixed
3 / 2 on Express brokers. With no AZ count, a broker count that isn't a multiple of 3 means 2 AZs. A cluster
whose JSON names a custom configuration needs that configuration's text (the CLI exits 2 without it); `lint`
skips the durability and topic checks and warns. A cluster counts as unauthenticated when Unauthenticated is on, when no IAM, SCRAM
or mTLS mechanism is on, or when a plaintext listener exists (a conservative reading).

CLI (inputs in any combination):
  python msk_config_lint.py --properties cfg.properties --cluster describe-cluster-v2.json
  python msk_config_lint.py --properties cfg.properties --brokers 2 --azs 2      # before the cluster exists
  python msk_config_lint.py --cluster-arn arn:aws:kafka:REGION:111122223333:cluster/example/... --region REGION
  --properties is the console's configuration text, or
  aws kafka describe-configuration-revision ... --query ServerProperties --output text | base64 -d.
Exit 0 nothing at or above --fail-on (default HIGH), 1 findings at or above it, 2 bad arguments, unreadable
input or a failed AWS call. --json prints the findings as JSON.

Scope: cluster-level defaults only. Per-topic overrides (kafka-configs --describe --entity-type topics) are
not visible here.

Python 3.10+, standard library; live mode imports boto3. Test: python -m pytest -q test_msk_config_lint.py
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from dataclasses import asdict, dataclass, replace

SEVERITIES = ("INFO", "WARN", "HIGH")
BOOL_KEYS = {
    "auto.create.topics.enable", "auto.leader.rebalance.enable", "unclean.leader.election.enable",
    "delete.topic.enable", "allow.everyone.if.no.acl.found", "log.cleaner.enable", "remote.storage.enable",
}
INT_KEYS = {
    "default.replication.factor", "min.insync.replicas", "num.partitions", "num.io.threads",
    "num.network.threads", "num.replica.fetchers", "replica.lag.time.max.ms", "socket.receive.buffer.bytes",
    "socket.request.max.bytes", "socket.send.buffer.bytes", "offsets.topic.replication.factor",
    "transaction.state.log.replication.factor", "transaction.state.log.min.isr", "log.retention.hours",
    "log.retention.minutes", "log.retention.ms", "log.retention.bytes", "log.segment.bytes", "log.segment.ms",
    "message.max.bytes", "replica.fetch.max.bytes", "replica.fetch.min.bytes", "replica.fetch.wait.max.ms",
    "replica.fetch.response.max.bytes", "group.initial.rebalance.delay.ms", "num.recovery.threads.per.data.dir",
    "log.roll.ms", "log.roll.hours", "log.cleaner.delete.retention.ms", "log.cleaner.min.compaction.lag.ms",
    "offsets.retention.minutes", "offsets.topic.num.partitions", "group.max.session.timeout.ms",
    "group.min.session.timeout.ms", "leader.imbalance.per.broker.percentage",
    "leader.imbalance.check.interval.seconds", "max.incremental.fetch.session.cache.slots",
    "transaction.max.timeout.ms", "transactional.id.expiration.ms", "producer.id.expiration.ms",
    "connections.max.idle.ms", "log.flush.interval.messages", "log.flush.interval.ms",
    "log.message.timestamp.before.max.ms", "log.message.timestamp.after.max.ms", "local.retention.ms",
    "local.retention.bytes",
}
KNOWN_KEYS = BOOL_KEYS | INT_KEYS | {
    "compression.type", "log.message.timestamp.type", "log.cleanup.policy", "log.message.format.version",
    "replica.selector.class", "zookeeper.session.timeout.ms", "zookeeper.connection.timeout.ms",
    "inter.broker.protocol.version", "remote.log.msk.disable.policy", "log.cleaner.threads",
}
REMOVED_IN_KAFKA4 = ("zookeeper.", "inter.broker.protocol.version", "log.message.format.version")
RF_KEYS = ("default.replication.factor", "offsets.topic.replication.factor",
           "transaction.state.log.replication.factor")
KEY_RE = re.compile(r"[a-z0-9]+(\.[a-z0-9_-]+)+")
INT_RE = re.compile(r"-?\d+")
PLAINTEXT_LISTENERS = {"PLAINTEXT", "TLS_PLAINTEXT"}


@dataclass(frozen=True)
class Finding:
    severity: str
    check: str
    where: str
    message: str


@dataclass(frozen=True)
class Cluster:
    brokers: int | None
    azs: int | None
    unauthenticated: bool = False        # some listener accepts clients without authentication
    authenticated: bool = False          # IAM, SASL/SCRAM or mTLS enabled
    acl_auth: bool = False               # SASL/SCRAM or mTLS: authorization comes from Kafka ACLs
    client_broker: str | None = None     # TLS | TLS_PLAINTEXT | PLAINTEXT
    in_cluster_tls: bool | None = None
    public_access: bool = False
    broker_logs: bool | None = None
    express: bool = False
    tiered: bool = False                 # StorageMode TIERED changes some MSK defaults
    kafka_version: str = ""
    config_arn: str | None = None
    config_revision: int | None = None
    name: str = "cluster"


# ---------------------------------------------------------------- parsing
def _logical_lines(text: str):
    """Java .properties: a line ending in an odd number of backslashes continues on the next line."""
    buf, start = "", None
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.lstrip() if buf else raw
        if start is None:
            start = no
        if not buf and line.lstrip()[:1] in ("#", "!"):     # comments never continue (Java rule)
            yield start, line
            start = None
            continue
        trailing = len(line) - len(line.rstrip("\\"))
        if trailing % 2:
            buf += line[:-1]
            continue
        yield start, buf + line
        buf, start = "", None
    if buf:
        yield start, buf


def _split_key(line: str):
    """Split at the first unescaped '=', ':' or whitespace (Java Properties.load rules)."""
    i = 0
    while i < len(line) and not (line[i] in "=:" or line[i].isspace()):
        i += 2 if line[i] == "\\" else 1
    key = re.sub(r"\\(.)", r"\1", line[:i])
    rest = line[i:].lstrip(" \t\f")
    if rest[:1] in ("=", ":"):
        rest = rest[1:]
    return key, rest.strip()


def parse_properties(text: str) -> tuple[dict, list[Finding]]:
    props, issues, bad_keys = {}, [], []
    for no, raw in _logical_lines(text):
        line = raw.strip()
        if not line or line[0] in "#!":
            continue
        key, value = _split_key(line)
        if not KEY_RE.fullmatch(key):
            bad_keys.append(no)
            issues.append(Finding("HIGH", "props.syntax", f"line {no}",
                                  f"not a Kafka property: {line[:50]!r}"))
            continue
        if key in props:
            issues.append(Finding("WARN", "props.duplicate", key,
                                  f"defined again on line {no}; the last value ({value!r}) wins"))
        props[key] = value
    if bad_keys and not props:
        raise ValueError("no Kafka properties found (is this a base64 ServerProperties blob or another file?)")
    return props, issues


def _bool(props: dict, key: str):
    return props[key].lower() == "true" if key in props else None


def _int(props: dict, key: str):
    value = props.get(key)
    return int(value) if value is not None and INT_RE.fullmatch(value) else None


def check_types(props: dict, cluster: Cluster | None = None) -> list[Finding]:
    out = []
    version = cluster.kafka_version if cluster else ""
    major4 = version[:1].isdigit() and int(version.split(".")[0]) >= 4
    kraft = "kraft" in version.lower() or major4

    def not_applicable(key: str) -> bool:      # zookeeper.* on any KRaft cluster; the other two only from 4.x
        return (kraft and key.startswith("zookeeper.")) or (major4 and key in REMOVED_IN_KAFKA4[1:])

    for key, value in props.items():
        if key in BOOL_KEYS and value.lower() not in ("true", "false"):
            hint = " (.properties has no inline comments)" if "#" in value else ""
            out.append(Finding("HIGH", "props.bad_value", key, f"expects true/false, got {value!r}{hint}"))
        elif key in INT_KEYS and _int(props, key) is None:
            out.append(Finding("HIGH", "props.bad_value", key, f"expects an integer, got {value!r}"))
        elif not_applicable(key):
            out.append(Finding("WARN", "props.not_applicable", key,
                               f"ignored on Kafka {version} (KRaft / removed in 4.x)"))
        elif key not in KNOWN_KEYS:
            close = difflib.get_close_matches(key, sorted(KNOWN_KEYS), n=1, cutoff=0.9)
            if close and not _antonym_variant(key, close[0]):
                out.append(Finding("WARN", "props.typo", key,
                                   f"unknown property; did you mean {close[0]!r}? Kafka ignores unknown keys silently"))
    return out


def _antonym_variant(a: str, b: str) -> bool:
    """'replica.fetch.min.bytes' vs '...max...': a different real key, not a typo."""
    pairs = {frozenset(p) for p in (("min", "max"), ("ms", "bytes"), ("before", "after"), ("hours", "minutes"))}
    ta, tb = a.split("."), b.split(".")
    diff = [(x, y) for x, y in zip(ta, tb) if x != y]
    return len(ta) == len(tb) and len(diff) == 1 and frozenset(diff[0]) in pairs


def load_cluster(doc: dict) -> Cluster:
    """Accepts describe-cluster-v2 or describe-cluster output (or the bare ClusterInfo object)."""
    if not isinstance(doc, dict):
        raise ValueError("cluster JSON must be an object")
    info = doc.get("ClusterInfo", doc)
    if not isinstance(info, dict):
        raise ValueError("cluster JSON has no ClusterInfo object")
    if info.get("ClusterType") == "SERVERLESS":
        raise ValueError("serverless clusters have no broker configuration to lint")
    prov = info.get("Provisioned") or info
    group = prov.get("BrokerNodeGroupInfo")
    if not isinstance(group, dict) and "NumberOfBrokerNodes" not in prov:
        raise ValueError("cluster JSON has neither BrokerNodeGroupInfo nor NumberOfBrokerNodes")
    group = group or {}
    connectivity = group.get("ConnectivityInfo") or {}
    # Client auth can be described in two places (cluster-level and multi-VPC connectivity): OR them.
    auths = [prov.get("ClientAuthentication") or {},
             (connectivity.get("VpcConnectivity") or {}).get("ClientAuthentication") or {}]

    def enabled(path):
        for a in auths:
            node = a
            for part in path:
                node = (node or {}).get(part) or {}
            if node.get("Enabled"):
                return True
        return False

    iam, scram, tls = enabled(("Sasl", "Iam")), enabled(("Sasl", "Scram")), enabled(("Tls",))
    transit = (prov.get("EncryptionInfo") or {}).get("EncryptionInTransit") or {}
    client_broker = transit.get("ClientBroker")
    logs = (prov.get("LoggingInfo") or {}).get("BrokerLogs")
    public = (connectivity.get("PublicAccess") or {}).get("Type", "DISABLED")
    sw = prov.get("CurrentBrokerSoftwareInfo") or {}
    return Cluster(
        brokers=prov.get("NumberOfBrokerNodes"),
        azs=len(group.get("ClientSubnets") or []) or None,
        # no mechanism enabled, unauthenticated enabled, or a plaintext listener (which never authenticates)
        unauthenticated=enabled(("Unauthenticated",)) or not (iam or scram or tls)
        or client_broker in PLAINTEXT_LISTENERS,
        authenticated=iam or scram or tls,
        acl_auth=scram or tls,
        client_broker=client_broker,
        in_cluster_tls=transit.get("InCluster"),
        public_access=public not in ("DISABLED", None),
        broker_logs=None if logs is None else any((v or {}).get("Enabled") for v in logs.values()),
        express=str(group.get("InstanceType", "")).startswith("express."),
        tiered=str(prov.get("StorageMode", "")).upper() == "TIERED",
        kafka_version=str(sw.get("KafkaVersion", "")),
        config_arn=sw.get("ConfigurationArn"),
        config_revision=sw.get("ConfigurationRevision"),
        name=info.get("ClusterName", "cluster"),
    )


# ---------------------------------------------------------------- checks
def msk_defaults(azs: int | None, express: bool = False, tiered: bool = False) -> dict:
    """MSK default configuration values (developer guide, Default Amazon MSK configuration). Express brokers
    fix RF 3, min ISR 2 and unclean leader election off; without tiered storage the unclean default is true."""
    two = azs == 2 and not express
    return {"default.replication.factor": "2" if two else "3", "min.insync.replicas": "1" if two else "2",
            "auto.create.topics.enable": "false",
            "unclean.leader.election.enable": "false" if express or tiered else "true",
            "allow.everyone.if.no.acl.found": "true"}


def _effective(props: dict, c: Cluster) -> dict:
    return {**msk_defaults(c.azs, c.express, c.tiered), **props}  # unspecified keys fall back to MSK defaults


def check_durability(props: dict, c: Cluster) -> list[Finding]:
    out = []
    eff = _effective(props, c)
    rf, isr = _int(eff, "default.replication.factor"), _int(eff, "min.insync.replicas")
    for key in RF_KEYS:
        value = _int(eff, key)
        if value is not None and c.brokers and value > c.brokers:
            consequence = ("topic creation without an explicit replication factor (including auto-created "
                           "topics) fails" if key == "default.replication.factor"
                           else "the internal topic cannot be created; consumer groups or transactions break")
            out.append(Finding("HIGH", "durability.rf_exceeds_brokers", key,
                               f"{value} > {c.brokers} brokers: {consequence}"))
    if rf == 1:
        out.append(Finding("HIGH", "durability.single_copy", "default.replication.factor",
                           "one replica: losing a broker loses data"))
    elif rf and c.azs and c.azs >= 3 and rf < 3:
        out.append(Finding("WARN", "durability.low_rf", "default.replication.factor",
                           f"RF {rf} on a {c.azs}-AZ cluster; MSK recommends RF 3"))
    achievable = min(rf, c.brokers) if rf and c.brokers else rf    # no topic can have more replicas than brokers
    if achievable and isr and isr >= achievable:
        out.append(Finding("HIGH", "durability.isr_blocks_writes", "min.insync.replicas",
                           f"min.insync.replicas {isr} >= {achievable} (the most replicas a topic can have here): "
                           "acks=all producers fail whenever one replica is down, which includes every MSK rolling "
                           "update (keep ISR <= RF-1)"))
    elif rf and rf >= 3 and isr == 1:
        out.append(Finding("WARN", "durability.weak_isr", "min.insync.replicas",
                           f"min.insync.replicas 1 with RF {rf}: acks=all is acknowledged by a single replica"))
    tx_rf, tx_isr = _int(eff, "transaction.state.log.replication.factor"), _int(eff, "transaction.state.log.min.isr")
    if tx_rf and tx_isr and tx_isr >= min(tx_rf, c.brokers or tx_rf):
        out.append(Finding("HIGH", "durability.isr_blocks_writes", "transaction.state.log.min.isr",
                           f"{tx_isr} >= transaction log replicas: transactions stall during rolling updates"))
    if _bool(eff, "unclean.leader.election.enable"):
        out.append(Finding("WARN", "durability.unclean_election", "unclean.leader.election.enable",
                           "an out-of-sync replica can become leader: acknowledged writes can be lost"))
    return out


def check_topics_and_acls(props: dict, c: Cluster) -> list[Finding]:
    out = []
    eff = _effective(props, c)
    if _bool(eff, "auto.create.topics.enable"):
        out.append(Finding("HIGH" if c.unauthenticated else "WARN", "topics.auto_create", "auto.create.topics.enable",
                           "any client that can reach the brokers creates topics by producing or fetching"
                           + (" (and this cluster accepts unauthenticated clients)" if c.unauthenticated else
                              "; a typo in a topic name silently creates a new topic")))
        if _int(eff, "num.partitions") == 1:
            out.append(Finding("INFO", "topics.single_partition", "num.partitions",
                               "auto-created topics get 1 partition: no consumer parallelism and no key spread"))
    default_allow = c.acl_auth and bool(_bool(eff, "allow.everyone.if.no.acl.found"))
    if default_allow:
        out.append(Finding("HIGH" if c.public_access else "WARN", "acl.default_allow", "allow.everyone.if.no.acl.found",
                           "true (MSK default): with SASL/SCRAM or mTLS, a resource without ACLs is open to every "
                           "authenticated principal" + (", reachable publicly" if c.public_access else "")
                           + "; set false and grant ACLs explicitly"))
    return out


def check_cluster(c: Cluster) -> list[Finding]:
    out, where = [], c.name
    if c.unauthenticated:
        out.append(Finding("HIGH", "security.unauthenticated", where,
                           "a listener accepts unauthenticated clients (unauthenticated access, no auth mechanism, "
                           "or a plaintext listener): anyone with network reach can produce, consume and administer"))
    if c.client_broker == "PLAINTEXT":
        out.append(Finding("HIGH", "security.plaintext", where, "client-broker traffic is plaintext only"))
    elif c.client_broker == "TLS_PLAINTEXT":
        out.append(Finding("WARN", "security.plaintext_allowed", where, "plaintext still allowed next to TLS"))
    if c.in_cluster_tls is False:
        out.append(Finding("HIGH", "security.no_incluster_tls", where, "broker-to-broker replication is unencrypted"))
    if c.public_access:
        out.append(Finding("HIGH" if c.unauthenticated else "WARN", "security.public_access", where,
                           "brokers have public IPs: restrict SG sources and rely on strong auth"))
    if c.azs == 2:
        out.append(Finding("WARN", "availability.two_az", where,
                           "2 AZs: an AZ outage halves capacity and RF is capped at 2; MSK recommends 3 AZs"))
    if c.broker_logs is False:
        out.append(Finding("WARN", "ops.no_broker_logs", where,
                           "broker logs not delivered to CloudWatch Logs, S3 or Firehose"))
    return out


def lint(props_text: str | None, cluster: Cluster) -> list[Finding]:
    if cluster.azs is None and cluster.brokers and cluster.brokers % 3:
        cluster = replace(cluster, azs=2)   # brokers are a multiple of the AZ count, so this cluster spans 2 AZs
    props, out = parse_properties(props_text) if props_text is not None else ({}, [])
    unknown_config = props_text is None and bool(cluster.config_arn)
    if props_text is not None:
        out += check_types(props, cluster)
        if cluster.express and any(k in props for k in ("default.replication.factor", "min.insync.replicas")):
            out.append(Finding("WARN", "props.express_read_only", "replication",
                               "Express brokers fix RF=3 and min ISR=2; these keys are read-only there"))
    elif unknown_config:
        name = cluster.config_arn.split("/")[-2] if "/" in cluster.config_arn else cluster.config_arn
        out.append(Finding("WARN", "config.not_supplied", "configuration",
                           f"cluster uses custom configuration {name} rev {cluster.config_revision}, which wasn't "
                           "supplied: durability and topic checks skipped; give --properties or use --cluster-arn"))
    elif cluster.brokers is not None:
        out.append(Finding("INFO", "config.default", "configuration", "no custom configuration: MSK defaults assumed"))
    if cluster.brokers is None:
        out.append(Finding("INFO", "cluster.unknown_size", "cluster",
                           "broker count unknown (give --cluster or --brokers): RF checks skipped"))
    if not unknown_config:   # MSK defaults would stand in for values the attached configuration may override
        out += check_durability(props, cluster) + check_topics_and_acls(props, cluster)
    out += check_cluster(cluster)
    out.append(Finding("INFO", "scope.cluster_defaults", "scope",
                       "cluster defaults only; per-topic overrides are not checked "
                       "(kafka-configs --describe --entity-type topics)"))
    return sorted(out, key=lambda f: (-SEVERITIES.index(f.severity), f.check, f.where))


# ---------------------------------------------------------------- I/O
def read_text(path: str) -> str:
    with open(path, "rb") as fh:
        raw = fh.read()
    return raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")


def fetch_live(cluster_arn: str, region: str | None, session=None):
    """Read-only: kafka DescribeClusterV2, then DescribeConfigurationRevision for the attached configuration."""
    if session is None:
        import boto3                     # only needed in live mode
        session = boto3.Session(region_name=region)
    kafka = session.client("kafka", region_name=region or session.region_name)
    doc = kafka.describe_cluster_v2(ClusterArn=cluster_arn)
    info = doc.get("ClusterInfo") or {}
    sw = (info.get("Provisioned") or {}).get("CurrentBrokerSoftwareInfo") or {}
    text = None
    if sw.get("ConfigurationArn"):
        rev = kafka.describe_configuration_revision(Arn=sw["ConfigurationArn"],
                                                    Revision=sw.get("ConfigurationRevision", 1))
        blob = rev["ServerProperties"]
        text = blob.decode("utf-8") if isinstance(blob, (bytes, bytearray)) else str(blob)
    return text, doc


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return number


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--properties", help="server.properties text file")
    ap.add_argument("--cluster", help="describe-cluster-v2 / describe-cluster JSON")
    ap.add_argument("--brokers", type=_positive_int, help="broker count when no cluster JSON")
    ap.add_argument("--azs", type=_positive_int, help="AZ count when no cluster JSON")
    ap.add_argument("--cluster-arn", help="live mode (read-only boto3)")
    ap.add_argument("--region")
    ap.add_argument("--fail-on", choices=SEVERITIES, default="HIGH")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="backslashreplace")
    try:
        if args.cluster_arn and (args.properties or args.cluster):
            raise ValueError("use either --cluster-arn (live) or file inputs, not both")
        if args.cluster_arn:
            text, doc = fetch_live(args.cluster_arn, args.region)
            cluster = load_cluster(doc)
        else:
            if not (args.properties or args.cluster or args.brokers or args.azs):
                raise ValueError("give --properties and/or --cluster (or --brokers/--azs), or --cluster-arn")
            text = read_text(args.properties) if args.properties else None
            cluster = load_cluster(json.loads(read_text(args.cluster))) if args.cluster else Cluster(None, None)
        cluster = replace(cluster, brokers=args.brokers or cluster.brokers, azs=args.azs or cluster.azs)
        if text is None and cluster.config_arn:
            raise ValueError("the cluster has a custom configuration attached; pass its text with --properties "
                             "(describe-configuration-revision) or use --cluster-arn, or durability isn't checked")
        findings = lint(text, cluster)
    except Exception as exc:              # unreadable input or AWS error: never a silent "clean"
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.severity:<5} {f.check:<32} {f.where}: {f.message}")
        counts = {s: sum(f.severity == s for f in findings) for s in reversed(SEVERITIES)}
        print("summary: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
    threshold = SEVERITIES.index(args.fail_on)
    return 1 if any(SEVERITIES.index(f.severity) >= threshold for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
