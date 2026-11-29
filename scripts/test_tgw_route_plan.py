"""Self-test for tgw_route_plan.py. No AWS needed: a fake EC2 client holds the route tables and attachments.

Run: python -m pytest -q test_tgw_route_plan.py
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

import tgw_route_plan as trp

TGW = "tgw-0example0000001"
EDGE_VPC, APPS_VPC = "vpc-0edge", "vpc-0apps"
VPCS = [
    {"name": "edge", "cidr": "10.0.0.0/16", "route_tables": ["rtb-0edge1", "rtb-0edge2"]},
    {"name": "apps", "cidr": "10.1.0.0/16", "route_tables": ["rtb-0apps1", "rtb-0apps2"]},
]


class AlreadyExists(Exception):
    response = {"Error": {"Code": "RouteAlreadyExists"}}


class NotFound(Exception):
    response = {"Error": {"Code": "InvalidRouteTableID.NotFound"}}


class FakeEC2:
    def __init__(self, tables: dict[str, tuple[str, list[dict]]], race: dict | None = None,
                 attached: tuple[str, ...] = (EDGE_VPC, APPS_VPC), cidrs: dict | None = None) -> None:
        self.cidrs = cidrs or {EDGE_VPC: ["10.0.0.0/16"], APPS_VPC: ["10.1.0.0/16"]}  # VpcId -> associated CIDRs
        self.tables = tables  # route_table -> (VpcId, routes)
        self.race = race or {}  # (rtb, cidr) -> route someone else adds just before our create
        self.attached = attached
        self.calls: list[tuple[str, str, str]] = []

    def describe_route_tables(self, RouteTableIds: list[str]) -> dict:  # noqa: N803 - boto3 names
        missing = [t for t in RouteTableIds if t not in self.tables]
        if missing:  # what EC2 does for an unknown ID
            raise NotFound(f"The routeTable ID '{missing[0]}' does not exist")
        return {"RouteTables": [{"RouteTableId": t, "VpcId": self.tables[t][0], "Routes": list(self.tables[t][1])}
                                for t in RouteTableIds]}

    def describe_vpcs(self, VpcIds: list[str]) -> dict:  # noqa: N803
        return {"Vpcs": [{"VpcId": v, "CidrBlock": self.cidrs[v][0],
                          "CidrBlockAssociationSet": [{"CidrBlock": c, "CidrBlockState": {"State": "associated"}}
                                                      for c in self.cidrs[v]]} for v in VpcIds]}

    def describe_transit_gateway_vpc_attachments(self, Filters: list[dict], NextToken: str | None = None) -> dict:  # noqa: N803
        assert Filters == [{"Name": "transit-gateway-id", "Values": [TGW]}]
        items = [{"VpcId": v, "State": "available"} for v in self.attached]
        if NextToken is None and len(items) > 1:  # two pages, to exercise NextToken
            return {"TransitGatewayVpcAttachments": items[:1], "NextToken": "p2"}
        return {"TransitGatewayVpcAttachments": items[1:] if NextToken else items}

    def create_route(self, RouteTableId: str, DestinationCidrBlock: str, TransitGatewayId: str) -> None:  # noqa: N803
        key = (RouteTableId, DestinationCidrBlock)
        if key in self.race:
            self.tables[RouteTableId][1].append(self.race.pop(key))
            raise AlreadyExists()
        self.calls.append(("create", RouteTableId, DestinationCidrBlock))
        self.tables[RouteTableId][1].append({"DestinationCidrBlock": DestinationCidrBlock,
                                             "TransitGatewayId": TransitGatewayId, "State": "active"})

    def replace_route(self, RouteTableId: str, DestinationCidrBlock: str, TransitGatewayId: str) -> None:  # noqa: N803
        self.calls.append(("replace", RouteTableId, DestinationCidrBlock))
        for route in self.tables[RouteTableId][1]:
            if route.get("DestinationCidrBlock") == DestinationCidrBlock:
                route.update(TransitGatewayId=TransitGatewayId, State="active")


def fresh_tables() -> dict[str, tuple[str, list[dict]]]:
    """Route tables before any TGW routes: local, plus an IGW on the edge side and an S3 prefix list in apps."""
    def edge() -> list[dict]:
        return [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"},
                {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0example"}]

    def apps() -> list[dict]:
        return [{"DestinationCidrBlock": "10.1.0.0/16", "GatewayId": "local"},
                {"DestinationPrefixListId": "pl-0example", "GatewayId": "vpce-0example"}]

    return {"rtb-0edge1": (EDGE_VPC, edge()), "rtb-0edge2": (EDGE_VPC, edge()),
            "rtb-0apps1": (APPS_VPC, apps()), "rtb-0apps2": (APPS_VPC, apps())}


def quiet(*_: object) -> None:
    pass


def test_plan_routes_each_table_to_the_other_vpc() -> None:
    got = {(r.route_table, r.destination) for r in trp.plan_routes(VPCS)}
    assert got == {("rtb-0edge1", "10.1.0.0/16"), ("rtb-0edge2", "10.1.0.0/16"),
                   ("rtb-0apps1", "10.0.0.0/16"), ("rtb-0apps2", "10.0.0.0/16")}


@pytest.mark.parametrize("label,spec", [
    ("overlap", [VPCS[0], {**VPCS[1], "cidr": "10.0.128.0/17"}]),
    ("host bits", [{**VPCS[0], "cidr": "10.0.0.1/16"}, VPCS[1]]),
    ("ipv6", [VPCS[0], {**VPCS[1], "cidr": "2600:1f18::/56"}]),
    ("no tables", [VPCS[0], {**VPCS[1], "route_tables": []}]),
    ("string not list", [VPCS[0], {**VPCS[1], "route_tables": "rtb-x"}]),
    ("dup name", [VPCS[0], {**VPCS[1], "name": "edge"}]),
    ("table in two vpcs", [VPCS[0], {**VPCS[1], "route_tables": ["rtb-0edge1"]}]),
    ("one vpc", [VPCS[0]]),
    ("not a list", None),
    ("missing cidr", [VPCS[0], {"name": "x", "route_tables": ["rtb-1"]}]),
])
def test_plan_rejects_bad_specs(label: str, spec: object) -> None:
    with pytest.raises(ValueError):
        trp.plan_routes(spec)  # type: ignore[arg-type]


def test_duplicate_table_in_one_vpc_is_planned_once() -> None:
    spec = [VPCS[0], {**VPCS[1], "route_tables": ["rtb-0apps1"] * 2}]
    assert [r.route_table for r in trp.plan_routes(spec)].count("rtb-0apps1") == 1


def test_three_spokes_get_full_mesh_through_the_hub() -> None:
    routes = trp.plan_routes(VPCS + [{"name": "shared", "cidr": "10.2.0.0/16", "route_tables": ["rtb-0s"]}])
    assert len(routes) == 2 * 2 + 2 * 2 + 1 * 2  # each table -> the 2 other VPCs
    assert {r.destination for r in routes if r.route_table == "rtb-0s"} == {"10.0.0.0/16", "10.1.0.0/16"}


def test_apply_creates_once_then_is_idempotent() -> None:
    ec2 = FakeEC2(fresh_tables())
    routes = trp.plan_routes(VPCS)
    assert len(trp.apply_routes(ec2, TGW, routes, log=quiet)) == 4
    assert trp.apply_routes(ec2, TGW, routes, log=quiet) == []  # second run changes nothing
    assert [c[0] for c in ec2.calls] == ["create"] * 4


def test_apply_repairs_a_blackholed_route() -> None:
    tables = fresh_tables()
    tables["rtb-0apps1"][1].append({"DestinationCidrBlock": "10.0.0.0/16", "TransitGatewayId": TGW,
                                    "State": "blackhole"})
    ec2 = FakeEC2(tables)
    changed = trp.apply_routes(ec2, TGW, trp.plan_routes(VPCS), log=quiet)
    assert ("replace", "rtb-0apps1", "10.0.0.0/16") in ec2.calls
    assert sum(c.startswith("~") for c in changed) == 1 and len(changed) == 4


def test_apply_refuses_to_replace_a_route_with_another_target() -> None:
    tables = fresh_tables()
    tables["rtb-0apps1"][1].append({"DestinationCidrBlock": "10.0.0.0/16", "VpcPeeringConnectionId": "pcx-0x"})
    ec2 = FakeEC2(tables)
    with pytest.raises(trp.RouteConflict, match="rtb-0apps1 10.0.0.0/16"):
        trp.apply_routes(ec2, TGW, trp.plan_routes(VPCS), log=quiet)
    assert ec2.calls == []  # checked before any change


def test_apply_refuses_tables_listed_under_the_wrong_vpc() -> None:
    tables = fresh_tables()
    tables["rtb-0apps2"] = (EDGE_VPC, tables["rtb-0apps2"][1])
    ec2 = FakeEC2(tables)
    with pytest.raises(trp.RouteConflict, match="line up"):
        trp.apply_routes(ec2, TGW, trp.plan_routes(VPCS), log=quiet)
    assert ec2.calls == []


def test_apply_refuses_a_vpc_without_an_attachment() -> None:
    ec2 = FakeEC2(fresh_tables(), attached=(EDGE_VPC,))
    with pytest.raises(trp.RouteConflict, match=APPS_VPC):
        trp.apply_routes(ec2, TGW, trp.plan_routes(VPCS), log=quiet)
    assert ec2.calls == []  # no half-routed state


def test_apply_tolerates_a_concurrent_identical_route_but_not_a_different_one() -> None:
    key = ("rtb-0apps1", "10.0.0.0/16")
    same = {"DestinationCidrBlock": "10.0.0.0/16", "TransitGatewayId": TGW, "State": "active"}
    assert len(trp.apply_routes(FakeEC2(fresh_tables(), race={key: same}), TGW, trp.plan_routes(VPCS),
                                log=quiet)) == 3
    other = {"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "igw-0x"}
    with pytest.raises(trp.RouteConflict, match="appeared with another target"):
        trp.apply_routes(FakeEC2(fresh_tables(), race={key: other}), TGW, trp.plan_routes(VPCS), log=quiet)


def _cli(argv: list[str], ec2: object = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = trp.main(argv, ec2=ec2)
    return code, out.getvalue(), err.getvalue()


def test_cli_plan_apply_and_exit_codes(tmp_path: Path) -> None:
    spec = tmp_path / "vpcs.json"
    spec.write_text(json.dumps({"vpcs": VPCS}), encoding="utf-8-sig")
    code, out, _ = _cli(["plan", "--spec", str(spec)])
    lines = out.splitlines()
    assert code == 0 and len(lines) == 4 and all(line.endswith("-> tgw") for line in lines)

    apply = ["apply", "--spec", str(spec), "--tgw", TGW, "--yes"]
    code, out, _ = _cli(apply, FakeEC2(fresh_tables()))
    assert code == 0 and "changed 4 route(s)" in out
    assert _cli(apply, FakeEC2(fresh_tables(), attached=()))[0] == 1  # pre-check refused

    class Broken(FakeEC2):
        def describe_route_tables(self, RouteTableIds: list[str]) -> dict:  # noqa: N803
            raise RuntimeError("AccessDenied")
    assert _cli(apply, Broken(fresh_tables()))[0] == 2  # failed AWS call

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"vpcs": [VPCS[0], {**VPCS[1], "cidr": "10.0.0.0/8"}]}), encoding="utf-8")
    assert _cli(["plan", "--spec", str(bad)])[0] == 2
    assert _cli(["plan", "--spec", str(tmp_path / "missing.json")])[0] == 2
    with pytest.raises(SystemExit) as exc:  # apply without --yes is an argparse error
        _cli(["apply", "--spec", str(spec), "--tgw", TGW])
    assert exc.value.code == 2


# ---------------------------------------------------------------- end to end
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "tgw_route_plan.py"
FIX = HERE / "fixtures" / "tgw_route_plan"
NO_AWS = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
NO_AWS.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
              PYTHONDONTWRITEBYTECODE="1")


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=NO_AWS, capture_output=True, text=True,
                          timeout=60)


def test_e2e_cli_plan_good_and_bad_specs() -> None:
    ok = run("plan", "--spec", str(FIX / "two_vpcs.json"))
    assert ok.returncode == 0, ok.stderr
    assert any("rtb-0apps2" in line and "10.0.0.0/16" in line for line in ok.stdout.splitlines())
    overlap = run("plan", "--spec", str(FIX / "overlapping_cidrs.json"))
    assert overlap.returncode == 2 and "overlaps" in overlap.stderr
    no_creds = run("apply", "--spec", str(FIX / "two_vpcs.json"), "--tgw", TGW, "--region", "us-east-1", "--yes")
    assert no_creds.returncode == 2 and "apply failed" in no_creds.stderr


def test_e2e_apply_against_moto(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("moto")
    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ec2 = boto3.client("ec2", region_name="us-east-1")
        vpcs, tables = {}, {}
        for name, cidr in (("edge", "10.0.0.0/16"), ("apps", "10.1.0.0/16")):
            vpc = ec2.create_vpc(CidrBlock=cidr)["Vpc"]["VpcId"]
            subnet = ec2.create_subnet(VpcId=vpc, CidrBlock=cidr.replace("0.0/16", "1.0/24"))["Subnet"]["SubnetId"]
            vpcs[name] = (vpc, subnet)
            tables[name] = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
        spec = tmp_path / "vpcs.json"
        spec.write_text(json.dumps({"vpcs": [{"name": n, "cidr": c, "route_tables": [tables[n]]}
                                             for n, c in (("edge", "10.0.0.0/16"), ("apps", "10.1.0.0/16"))]}))
        tgw = ec2.create_transit_gateway(Description="hub")["TransitGateway"]["TransitGatewayId"]
        argv = ["apply", "--spec", str(spec), "--tgw", tgw, "--region", "us-east-1", "--yes"]

        ec2.create_transit_gateway_vpc_attachment(TransitGatewayId=tgw, VpcId=vpcs["edge"][0], SubnetIds=[vpcs["edge"][1]])
        assert trp.main(argv) == 1  # apps has no attachment yet: refused before any route is written
        assert not [r for r in ec2.describe_route_tables(RouteTableIds=[tables["edge"]])["RouteTables"][0]["Routes"]
                    if r.get("TransitGatewayId")]

        ec2.create_transit_gateway_vpc_attachment(TransitGatewayId=tgw, VpcId=vpcs["apps"][0], SubnetIds=[vpcs["apps"][1]])
        assert trp.main(argv) == 0
        for name, other in (("edge", "10.1.0.0/16"), ("apps", "10.0.0.0/16")):
            routes = ec2.describe_route_tables(RouteTableIds=[tables[name]])["RouteTables"][0]["Routes"]
            assert any(r.get("DestinationCidrBlock") == other and r.get("TransitGatewayId") == tgw for r in routes)
        code, out, _ = _cli(argv)
        assert code == 0 and "changed 0 route(s)" in out  # idempotent second run


# ---------------------------------------------------------------- review fixes
def test_apply_refuses_a_spec_cidr_that_is_not_the_vpcs() -> None:
    typo = [VPCS[0], {**VPCS[1], "cidr": "10.11.0.0/16"}]  # the apps VPC is really 10.1.0.0/16
    ec2 = FakeEC2(fresh_tables())
    with pytest.raises(trp.RouteConflict, match="10.11.0.0/16"):
        trp.apply_routes(ec2, TGW, trp.plan_routes(typo), log=quiet)
    assert ec2.calls == []


def test_apply_accepts_a_secondary_cidr_association() -> None:
    spec = [VPCS[0], {**VPCS[1], "cidr": "10.2.0.0/16"}]
    ec2 = FakeEC2(fresh_tables(), cidrs={EDGE_VPC: ["10.0.0.0/16"], APPS_VPC: ["10.1.0.0/16", "10.2.0.0/16"]})
    assert len(trp.apply_routes(ec2, TGW, trp.plan_routes(spec), log=quiet)) == 4


def test_missing_route_table_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    spec = tmp_path / "vpcs.json"
    spec.write_text(json.dumps({"vpcs": [VPCS[0], {**VPCS[1], "route_tables": ["rtb-0gone"]}]}), encoding="utf-8")
    code, _, err = _cli(["apply", "--spec", str(spec), "--tgw", TGW, "--yes"], FakeEC2(fresh_tables()))
    assert code == 1 and "rtb-0gone" in err


@pytest.mark.parametrize("name", [["edge"], "", 5, None])
def test_vpc_name_must_be_a_non_empty_string(name: object, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        trp.plan_routes([{**VPCS[0], "name": name}, VPCS[1]])
    spec = tmp_path / "vpcs.json"
    spec.write_text(json.dumps({"vpcs": [{**VPCS[0], "name": name}, VPCS[1]]}), encoding="utf-8")
    assert _cli(["plan", "--spec", str(spec)])[0] == 2
