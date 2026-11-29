"""Tests for ecs_taskdef.py. Offline; no AWS needed.

Run: python -m pytest -q test_ecs_taskdef.py
"""

import copy
import json

import pytest

from ecs_taskdef import (
    InputError, classify_subnets, lint, lint_run_network, main, new_revision_payload, parse_dax_endpoint,
)

ROLE = "arn:aws:iam::111122223333:role/ecs-role"
DAX = "daxs://app-cache.abc123.dax-clusters.us-east-1.amazonaws.com"
# describe-task-definition --include TAGS output with typical problems: one role for both, :latest
DESCRIBED = {
    "taskDefinition": {
        "taskDefinitionArn": "arn:aws:ecs:us-east-1:111122223333:task-definition/web-app:3",
        "family": "web-app", "revision": 3, "status": "ACTIVE",
        "taskRoleArn": ROLE, "executionRoleArn": ROLE, "networkMode": "awsvpc",
        "requiresCompatibilities": ["FARGATE"], "cpu": "512", "memory": "1024",
        "compatibilities": ["EC2", "FARGATE"],
        "requiresAttributes": [{"name": "com.amazonaws.ecs.capability.logging-driver.awslogs"}],
        "registeredAt": "2026-01-01T00:00:00Z", "registeredBy": "arn:aws:sts::111122223333:assumed-role/x/y",
        "containerDefinitions": [{
            "name": "web", "image": "111122223333.dkr.ecr.us-east-1.amazonaws.com/web-app:latest",
            "portMappings": [{"containerPort": 5000}],
            "environment": [{"name": "DB_BACKEND", "value": "dynamodb"}],
            "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/web-app"}}}],
    },
    "tags": [{"key": "app", "value": "web"}],
}


def codes(findings):
    return {f.code for f in findings}


def one(env=None, image="repo:v1", logs=True):
    c = {"name": "w", "image": image, "environment": env or []}
    if logs:
        c["logConfiguration"] = {"logDriver": "awslogs"}
    return {"containerDefinitions": [c]}


@pytest.fixture
def td_file(tmp_path):
    path = tmp_path / "td.json"
    path.write_text(json.dumps(DESCRIBED), encoding="utf-8")
    return path


def test_revise_drops_read_only_fields_keeps_tags_and_does_not_mutate():
    before = json.dumps(DESCRIBED, sort_keys=True)
    payload = new_revision_payload(DESCRIBED, {"CACHE_ENDPOINT": DAX, "DB_BACKEND": "dax"})
    assert json.dumps(DESCRIBED, sort_keys=True) == before
    for key in ("taskDefinitionArn", "revision", "status", "registeredAt", "registeredBy", "requiresAttributes",
                "compatibilities"):
        assert key not in payload
    assert payload["family"] == "web-app" and payload["tags"] == [{"key": "app", "value": "web"}]
    assert payload["containerDefinitions"][0]["environment"] == [
        {"name": "DB_BACKEND", "value": "dax"}, {"name": "CACHE_ENDPOINT", "value": DAX}]
    assert "dax.bad_endpoint" not in codes(lint(payload))


def test_revise_needs_container_name_when_ambiguous_and_keeps_valueless_env():
    td = {"containerDefinitions": [{"name": "a"}, {"name": "b", "environment": [{"name": "A"}]}]}
    with pytest.raises(InputError):
        new_revision_payload(td, {"X": "1"})
    assert new_revision_payload(td, {"X": "1"}, "b")["containerDefinitions"][1]["environment"] == [
        {"name": "A", "value": ""}, {"name": "X", "value": "1"}]
    with pytest.raises(InputError):
        new_revision_payload(td, {"X": "1"}, "nope")


def test_lint_the_starting_task_definition():
    assert codes(lint(DESCRIBED)) == {"iam.shared_role", "image.mutable_tag"}


@pytest.mark.parametrize("value,expected", [
    (DAX.replace("daxs", "dax", 1), {"dax.plaintext"}),
    (DAX + ":8111", {"dax.port_mismatch"}),
    (DAX.replace("daxs", "dax", 1) + ":9111", {"dax.plaintext", "dax.port_mismatch"}),
    ("daxs://app-cache", {"dax.bad_endpoint"}),
    ("app-cache.abc123.dax-clusters.us-east-1.amazonaws.com:8111", {"dax.bad_endpoint"}),  # no scheme
    (DAX, set()),
    ("dynamodb", set()),
])
def test_dax_endpoints_in_any_env_var(value, expected):
    assert codes(lint(one([{"name": "CACHE", "value": value}]))) == expected


def test_parse_dax_endpoint():
    assert parse_dax_endpoint(DAX)["port"] == 9111
    assert parse_dax_endpoint(DAX.replace("daxs", "dax", 1))["port"] == 8111
    assert parse_dax_endpoint(DAX + ":9111")["cluster"] == "app-cache"
    assert parse_dax_endpoint("daxs://c.abc.dax-clusters.cn-north-1.amazonaws.com.cn")["region"] == "cn-north-1"


@pytest.mark.parametrize("image,flagged", [
    ("host:5000/repo", True), ("host:5000/repo:v1", False), ("repo:latest", True), ("repo@sha256:ab", False),
    ("", True)])
def test_image_tag_parsing(image, flagged):
    assert ("image.mutable_tag" in codes(lint(one(image=image)))) is flagged


@pytest.mark.parametrize("name,flagged", [
    ("DB_PASSWORD", True), ("API_KEY", True), ("secret", True), ("BYPASS_CACHE", False), ("MAX_TOKENS", False)])
def test_secret_name_word_match(name, flagged):
    assert ("env.secret_like" in codes(lint(one([{"name": name, "value": "x"}])))) is flagged


def test_missing_logs():
    assert codes(lint(one(logs=False))) == {"logs.missing"}


SUBNETS = {"Subnets": [{"SubnetId": "subnet-pub", "VpcId": "vpc-1"},
                       {"SubnetId": "subnet-priv", "VpcId": "vpc-1"},
                       {"SubnetId": "subnet-main", "VpcId": "vpc-1"}]}
RTS = {"RouteTables": [
    {"VpcId": "vpc-1", "Associations": [{"SubnetId": "subnet-pub"}],
     "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1"}]},
    {"VpcId": "vpc-1", "Associations": [{"SubnetId": "subnet-priv"}],
     "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}]},
    {"VpcId": "vpc-1", "Associations": [{"Main": True}], "Routes": [{"DestinationCidrBlock": "10.0.0.0/16"}]},
]}


def test_classify_subnets_explicit_and_main_table():
    assert classify_subnets(SUBNETS, RTS) == {"subnet-pub": True, "subnet-priv": False, "subnet-main": False}


def test_run_network_public_ip_with_private_subnet_is_error():
    public = classify_subnets(SUBNETS, RTS)
    assert codes(lint_run_network(public, ["subnet-pub", "subnet-priv"], True)) == {"net.public_ip_private_subnet"}
    assert lint_run_network(public, ["subnet-pub"], True) == []
    assert codes(lint_run_network(public, ["subnet-pub"], False)) == {"net.public_subnet_no_ip"}
    with pytest.raises(InputError):
        lint_run_network(public, ["subnet-nope"], True)


def test_blackhole_igw_route_and_missing_main_table():
    rts = {"RouteTables": [{"VpcId": "vpc-1", "Associations": [{"SubnetId": "subnet-pub"}],
                            "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1",
                                        "State": "blackhole"}]}]}
    public = classify_subnets(SUBNETS, rts)
    assert public == {"subnet-pub": False, "subnet-priv": None, "subnet-main": None}
    with pytest.raises(InputError):
        lint_run_network(public, ["subnet-main"], True)


def test_cli_exit_codes(tmp_path, capsys, td_file):
    out = tmp_path / "new.json"
    assert main(["revise", str(td_file), "--set", f"CACHE_ENDPOINT={DAX}", "-o", str(out)]) == 0
    assert json.loads(out.read_text())["containerDefinitions"][0]["environment"][-1]["value"] == DAX
    assert main(["revise", str(td_file), "--set", "novalue"]) == 2
    assert main(["lint", str(tmp_path / "missing.json")]) == 2
    (tmp_path / "s.json").write_text(json.dumps(SUBNETS))
    (tmp_path / "r.json").write_text(json.dumps(RTS))
    capsys.readouterr()
    assert main(["network", "--subnets", str(tmp_path / "s.json"), "--route-tables", str(tmp_path / "r.json"),
                 "--use", "subnet-pub,subnet-priv", "--public-ip"]) == 1
    assert "subnet-priv: private" in capsys.readouterr().out


def test_revise_stdout_is_pure_json_and_file_is_written_on_lint_errors(tmp_path, capsys, td_file):
    assert main(["revise", str(td_file), "--set", "DB_BACKEND=dax"]) == 0
    assert json.loads(capsys.readouterr().out)["family"] == "web-app"
    out = tmp_path / "bad.json"
    assert main(["revise", str(td_file), "--set", "CACHE_ENDPOINT=daxs://typo", "-o", str(out)]) == 1
    assert json.loads(out.read_text())["containerDefinitions"][0]["environment"][-1]["value"] == "daxs://typo"


def test_cli_bad_inputs_exit_2(tmp_path, td_file):
    utf16 = tmp_path / "td16.json"
    utf16.write_bytes(json.dumps(DESCRIBED).encode("utf-16"))  # what PowerShell 5 `>` produces
    assert main(["lint", str(utf16)]) == 0                      # warnings only
    bad_docs = {"list.json": [], "nocd.json": {"family": "f"}, "cdobj.json": {"containerDefinitions": {"a": 1}},
                "cdstr.json": {"containerDefinitions": ["x"]},
                "env.json": {"containerDefinitions": [{"name": "w", "environment": [{"value": "no name"}]}]}}
    for name, doc in bad_docs.items():
        (tmp_path / name).write_text(json.dumps(doc))
        assert main(["lint", str(tmp_path / name)]) == 2, name
    assert main(["revise", str(tmp_path / "env.json"), "--set", "a=b"]) == 2
    assert main(["revise", str(td_file), "--set", "a=b", "-o", str(tmp_path / "no" / "dir.json")]) == 2
    (tmp_path / "s.json").write_text(json.dumps(SUBNETS))
    (tmp_path / "r.json").write_text(json.dumps(RTS))
    assert main(["network", "--subnets", str(tmp_path / "s.json"), "--route-tables", str(tmp_path / "r.json"),
                 "--use", ","]) == 2


@pytest.mark.parametrize("subnets,rts", [
    ([], RTS), (SUBNETS, []), ({"Subnets": [{"SubnetId": "s"}]}, RTS),
    (SUBNETS, {"RouteTables": [{"Associations": [{"Main": True}]}]}), (SUBNETS, {"RouteTables": ["x"]})])
def test_network_bad_documents_exit_2(tmp_path, subnets, rts):
    (tmp_path / "s.json").write_text(json.dumps(subnets))
    (tmp_path / "r.json").write_text(json.dumps(rts))
    assert main(["network", "--subnets", str(tmp_path / "s.json"), "--route-tables", str(tmp_path / "r.json"),
                 "--use", "subnet-pub"]) == 2


def test_payload_is_a_valid_register_request():
    botocore_session = pytest.importorskip("botocore.session")
    from botocore.validate import ParamValidator

    payload = copy.deepcopy(new_revision_payload(DESCRIBED, {"CACHE_ENDPOINT": DAX}))
    shape = botocore_session.get_session().get_service_model("ecs").operation_model("RegisterTaskDefinition").input_shape
    report = ParamValidator().validate(payload, shape)
    assert not report.has_errors(), report.generate_report()


# ---------------------------------------------------------------- end to end: CLI subprocess, and moto for ECS and EC2

import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

SCRIPT = Path(__file__).with_name("ecs_taskdef.py")
FIX = Path("fixtures") / "ecs_taskdef"  # relative to cwd = the scripts folder


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, timeout=120)


def test_e2e_lint_revise_network_and_bad_input(tmp_path):
    r = cli("lint", FIX / "task_definition.json")
    assert r.returncode == 0 and "iam.shared_role" in r.stderr and "image.mutable_tag" in r.stderr, r.stderr
    out = tmp_path / "new.json"
    r = cli("revise", FIX / "task_definition.json", "--set", f"CACHE_ENDPOINT={DAX}", "-o", out)
    assert r.returncode == 0, r.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert "revision" not in payload and payload["containerDefinitions"][0]["environment"][-1]["value"] == DAX
    r = cli("revise", FIX / "task_definition.json", "--set", "CACHE_ENDPOINT=daxs://typo")
    assert r.returncode == 1 and "dax.bad_endpoint" in r.stderr and json.loads(r.stdout)["family"] == "web-app"
    net = ["network", "--subnets", FIX / "subnets.json", "--route-tables", FIX / "route_tables.json", "--public-ip"]
    r = cli(*net, "--use", "subnet-pub,subnet-priv")
    assert r.returncode == 1 and "net.public_ip_private_subnet" in r.stderr and "subnet-priv: private" in r.stdout
    assert cli(*net, "--use", "subnet-pub").returncode == 0
    r = cli("lint", FIX / "not_a_task_definition.json")
    assert r.returncode == 2 and "containerDefinitions" in r.stderr


@pytest.fixture
def aws(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3


def test_moto_describe_revise_register_round_trip(aws, tmp_path):
    ecs = aws.client("ecs", region_name="us-east-1")
    ecs.register_task_definition(
        family="web-app", taskRoleArn="arn:aws:iam::123456789012:role/web-task",
        executionRoleArn="arn:aws:iam::123456789012:role/web-exec",
        containerDefinitions=[{"name": "web", "image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/web:1.0",
                               "memory": 512, "environment": [{"name": "DB_BACKEND", "value": "dynamodb"}],
                               "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/web"}}}],
        tags=[{"key": "app", "value": "web"}])
    described = ecs.describe_task_definition(taskDefinition="web-app", include=["TAGS"])
    described.pop("ResponseMetadata")
    src, out = tmp_path / "td.json", tmp_path / "new.json"
    src.write_text(json.dumps(described, default=str), encoding="utf-8")
    assert main(["revise", str(src), "--set", f"CACHE_ENDPOINT={DAX}", "-o", str(out)]) == 0
    registered = ecs.register_task_definition(**json.loads(out.read_text(encoding="utf-8")))["taskDefinition"]
    assert registered["revision"] == 2
    assert {"name": "CACHE_ENDPOINT", "value": DAX} in registered["containerDefinitions"][0]["environment"]
    assert ecs.list_tags_for_resource(resourceArn=registered["taskDefinitionArn"])["tags"] == [{"key": "app", "value": "web"}]


def test_moto_network_reads_real_route_tables(aws, tmp_path, capsys):
    ec2 = aws.client("ec2", region_name="us-east-1")
    vpc = ec2.create_vpc(CidrBlock="10.10.0.0/16")["Vpc"]["VpcId"]
    pub = ec2.create_subnet(VpcId=vpc, CidrBlock="10.10.1.0/24", AvailabilityZone="us-east-1a")["Subnet"]["SubnetId"]
    priv = ec2.create_subnet(VpcId=vpc, CidrBlock="10.10.3.0/24", AvailabilityZone="us-east-1b")["Subnet"]["SubnetId"]
    igw = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc)
    rt = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
    ec2.create_route(RouteTableId=rt, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw)
    ec2.associate_route_table(RouteTableId=rt, SubnetId=pub)          # priv stays on the VPC's main table
    flt = [{"Name": "vpc-id", "Values": [vpc]}]
    (tmp_path / "s.json").write_text(json.dumps(ec2.describe_subnets(Filters=flt)), encoding="utf-8")
    (tmp_path / "r.json").write_text(json.dumps(ec2.describe_route_tables(Filters=flt)), encoding="utf-8")
    net = ["network", "--subnets", str(tmp_path / "s.json"), "--route-tables", str(tmp_path / "r.json"), "--public-ip"]
    assert main([*net, "--use", f"{pub},{priv}"]) == 1
    printed = capsys.readouterr()
    assert f"{pub}: public" in printed.out and f"{priv}: private" in printed.out
    assert "net.public_ip_private_subnet" in printed.err
    assert main([*net, "--use", pub]) == 0


def test_deep_or_huge_json_and_empty_containers_are_bad_input(tmp_path):
    docs = {"deep.json": "[" * 100000 + "]" * 100000,
            "huge.json": '{"containerDefinitions": [{"name": "w"}], "x": ' + "9" * 5000 + "}",
            "empty.json": json.dumps({"family": "f", "containerDefinitions": []})}
    for name, text in docs.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        assert main(["lint", str(tmp_path / name)]) == 2, name
