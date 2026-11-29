"""Plan and apply hub-and-spoke VPC routes through an AWS Transit Gateway.

Every listed route table gets one route to every *other* VPC's CIDR, with the transit gateway as the target.
The TGW route table learns the VPC CIDRs through propagation; the subnet route tables still need these routes,
and missing either side breaks the path. Typing the CIDRs by hand goes wrong in one typical way: a route to the
VPC's own CIDR instead of the other VPC's. The plan derives each destination from the other VPCs, so it can't.

- `plan_routes(vpcs)`: the routes to create. Refuses overlapping CIDRs, IPv6, duplicate names, a route table
  listed under two VPCs, and VPCs without route tables (ValueError).
- `apply_routes(ec2, tgw_id, routes)`: creates missing routes and repairs blackholed ones. Before any change it
  checks that each spec VPC maps to one real VPC whose CIDRs include the spec's CIDR (DescribeVpcs), that every
  VPC has an available attachment to this TGW, and
  that no wanted destination already routes somewhere else (an IGW, a peering, another TGW). It never replaces
  such a route (RouteConflict). Routes with prefix-list or IPv6 destinations are left alone.
- CLI: `plan` (offline) and `apply` (boto3, needs `--yes`).

    python tgw_route_plan.py plan  --spec vpcs.json
    python tgw_route_plan.py apply --spec vpcs.json --tgw tgw-0123456789abcdef0 --region us-east-1 --yes

vpcs.json:
    {"vpcs": [{"name": "edge", "cidr": "10.0.0.0/16", "route_tables": ["rtb-0aaa", "rtb-0bbb"]},
              {"name": "apps", "cidr": "10.1.0.0/16", "route_tables": ["rtb-0ccc", "rtb-0ddd"]}]}

Exit codes: 0 planned or applied; 1 a pre-check refused the apply (conflicting route, missing attachment, a spec
CIDR the VPC doesn't have, route tables that are missing or don't match the spec); 2 bad arguments, a bad spec or a failed AWS call. A failure part-way through
`apply` prints each route as it changes, so you can see what was done.
Python 3.10+, standard library; boto3 only for `apply`. Test: python -m pytest -q test_tgw_route_plan.py
"""

from __future__ import annotations

import argparse
import ipaddress
import itertools
import json
import sys
from typing import Any, Callable, NamedTuple


class Route(NamedTuple):
    route_table: str
    destination: str
    vpc: str  # the spec name of the VPC that owns this route table
    to_vpc: str = ""  # the spec name of the VPC the destination belongs to


class RouteConflict(RuntimeError):
    """A pre-check refused the apply; nothing was changed."""


def plan_routes(vpcs: list[dict]) -> list[Route]:
    """Every route table gets a route to every other VPC's CIDR."""
    if not isinstance(vpcs, list) or len(vpcs) < 2:
        raise ValueError("spec needs a 'vpcs' list with at least two VPCs")
    nets = {}
    for vpc in vpcs:
        if not isinstance(vpc, dict) or "name" not in vpc or "cidr" not in vpc:
            raise ValueError(f"each VPC needs 'name', 'cidr' and 'route_tables': {vpc!r}")
        name, cidr = vpc["name"], vpc["cidr"]
        if not isinstance(name, str) or not name:
            raise ValueError(f"each VPC name must be a non-empty string, got {name!r}")
        try:
            net = ipaddress.ip_network(cidr)  # strict: rejects host bits such as 10.0.0.1/16
        except (TypeError, ValueError) as err:
            raise ValueError(f"{name}: bad CIDR {cidr!r}: {err}") from None
        if net.version != 4:
            raise ValueError(f"{name}: only IPv4 CIDRs are supported, got {cidr}")
        if name in nets:
            raise ValueError(f"VPC names must be unique: {name!r} repeats")
        nets[name] = net
        tables = vpc.get("route_tables")
        if not isinstance(tables, list) or not tables or not all(isinstance(t, str) and t for t in tables):
            raise ValueError(f"{name}: route_tables must be a non-empty list of route table IDs")
    for (a, net_a), (b, net_b) in itertools.combinations(nets.items(), 2):
        if net_a.overlaps(net_b):
            raise ValueError(f"{a} {net_a} overlaps {b} {net_b}: the TGW can't route between them")

    owner: dict[str, str] = {}
    for vpc in vpcs:
        for rtb in vpc["route_tables"]:
            if owner.setdefault(rtb, vpc["name"]) != vpc["name"]:
                raise ValueError(f"{rtb} is listed under both {owner[rtb]} and {vpc['name']}")

    routes = [
        Route(rtb, str(nets[other["name"]]), vpc["name"], other["name"])
        for vpc in vpcs
        for rtb in vpc["route_tables"]
        for other in vpcs
        if other["name"] != vpc["name"]
    ]
    return list(dict.fromkeys(routes))  # a table listed twice under one VPC is planned once


def _describe(ec2: Any, tables: list[str]) -> tuple[dict, dict]:
    """(route_table -> VpcId, (route_table, cidr) -> route) for plain IPv4 CIDR routes."""
    vpc_of, existing = {}, {}
    for table in ec2.describe_route_tables(RouteTableIds=tables)["RouteTables"]:
        vpc_of[table["RouteTableId"]] = table["VpcId"]
        for route in table.get("Routes", []):
            if "DestinationCidrBlock" in route:  # prefix-list and IPv6 routes are ignored
                existing[(table["RouteTableId"], route["DestinationCidrBlock"])] = route
    return vpc_of, existing


def attached_vpcs(ec2: Any, tgw_id: str) -> set[str]:
    """VPC IDs with an available VPC attachment to this transit gateway."""
    found: set[str] = set()
    kwargs: dict = {"Filters": [{"Name": "transit-gateway-id", "Values": [tgw_id]}]}
    while True:
        page = ec2.describe_transit_gateway_vpc_attachments(**kwargs)
        found |= {a["VpcId"] for a in page.get("TransitGatewayVpcAttachments", [])
                  if str(a.get("State", "")).lower() == "available"}
        if not page.get("NextToken"):
            return found
        kwargs["NextToken"] = page["NextToken"]


def apply_routes(ec2: Any, tgw_id: str, routes: list[Route], log: Callable[[str], Any] = print) -> list[str]:
    """Create missing routes and repair blackholed ones; skip routes already in place. Returns what changed."""
    tables = sorted({r.route_table for r in routes})
    try:
        vpc_of, existing = _describe(ec2, tables)
    except Exception as err:  # EC2 raises for an unknown ID instead of leaving it out
        if getattr(err, "response", {}).get("Error", {}).get("Code") == "InvalidRouteTableID.NotFound":
            raise RouteConflict(f"route tables not found: {err}") from err
        raise
    missing = [t for t in tables if t not in vpc_of]
    if missing:
        raise RouteConflict(f"route tables not found: {', '.join(missing)}")

    real: dict[str, set[str]] = {}
    for r in routes:
        real.setdefault(r.vpc, set()).add(vpc_of[r.route_table])
    if any(len(ids) != 1 for ids in real.values()) or len({next(iter(i)) for i in real.values()}) != len(real):
        raise RouteConflict(f"route tables don't line up with the spec's VPCs: {real}")

    real_id = {name: next(iter(ids)) for name, ids in real.items()}
    cidrs = {v["VpcId"]: {a["CidrBlock"] for a in v.get("CidrBlockAssociationSet", [])
                          if str((a.get("CidrBlockState") or {}).get("State", "associated")) == "associated"}
             | ({v["CidrBlock"]} if v.get("CidrBlock") else set())
             for v in ec2.describe_vpcs(VpcIds=sorted(set(real_id.values())))["Vpcs"]}
    wrong = sorted(f"{name}: spec says {dest}, {real_id[name]} has {', '.join(sorted(cidrs.get(real_id[name], ()))) or 'none'}"
                   for name, dest in {r.to_vpc: r.destination for r in routes if r.to_vpc}.items()
                   if name in real_id and dest not in cidrs.get(real_id[name], set()))
    if wrong:  # a typo would route someone else's range (or steal part of one) to the TGW
        raise RouteConflict("spec CIDRs don't match the VPCs: " + "; ".join(wrong))

    attached = attached_vpcs(ec2, tgw_id)
    unattached = sorted(next(iter(ids)) for ids in real.values() if next(iter(ids)) not in attached)
    if unattached:
        raise RouteConflict(f"no available attachment to {tgw_id} in {', '.join(unattached)}: attach first "
                            "(and wait for available), then route")

    conflicts = [
        f"{r.route_table} {r.destination} -> "
        f"{existing[k].get('TransitGatewayId') or existing[k].get('GatewayId') or 'another target'}"
        for r in routes
        if (k := (r.route_table, r.destination)) in existing
        and existing[k].get("TransitGatewayId") != tgw_id
    ]
    if conflicts:
        raise RouteConflict("routes already exist with another target (not replaced): " + "; ".join(conflicts))

    changed: list[str] = []
    for r in routes:
        current = existing.get((r.route_table, r.destination))
        args = {"RouteTableId": r.route_table, "DestinationCidrBlock": r.destination, "TransitGatewayId": tgw_id}
        if current is None:
            try:
                ec2.create_route(**args)
            except Exception as err:  # someone added it after we looked
                if getattr(err, "response", {}).get("Error", {}).get("Code") != "RouteAlreadyExists":
                    raise
                _, now = _describe(ec2, [r.route_table])
                if (now.get((r.route_table, r.destination)) or {}).get("TransitGatewayId") != tgw_id:
                    raise RouteConflict(f"{r.route_table} {r.destination} appeared with another target") from err
                continue
            changed.append(f"+ {r.route_table} {r.destination}")
        elif str(current.get("State", "")).lower() == "blackhole":  # e.g. after the attachment was recreated
            ec2.replace_route(**args)
            changed.append(f"~ {r.route_table} {r.destination} (was blackhole)")
        else:
            continue
        log("  " + changed[-1])  # print as we go, so a failure part-way shows what changed
    return changed


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hub-and-spoke routes through a transit gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="print the routes that would be created (offline)")
    plan.add_argument("--spec", required=True)
    apply = commands.add_parser("apply", help="create the routes (boto3)")
    apply.add_argument("--spec", required=True)
    apply.add_argument("--tgw", required=True, help="transit gateway ID")
    apply.add_argument("--region", help="default: boto3's usual region resolution")
    apply.add_argument("--yes", action="store_true", required=True,
                       help="required: confirms the route tables will be changed")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, ec2: Any = None) -> int:
    args = _parse_args(argv)
    try:
        with open(args.spec, encoding="utf-8-sig") as f:  # -sig: PowerShell redirection can add a BOM
            spec = json.load(f)
        routes = plan_routes(spec.get("vpcs") if isinstance(spec, dict) else None)
    except (OSError, ValueError) as err:
        print(f"bad spec: {err}", file=sys.stderr)
        return 2

    if args.command == "plan":
        for r in routes:
            print(f"{r.vpc:12} {r.route_table:24} {r.destination:18} -> tgw")
        return 0

    try:
        if ec2 is None:
            import boto3  # only apply calls AWS

            ec2 = boto3.client("ec2", region_name=args.region)
        changed = apply_routes(ec2, args.tgw, routes)
    except RouteConflict as err:
        print(f"refused: {err}", file=sys.stderr)
        return 1
    except Exception as err:  # ClientError, NoCredentialsError, ...
        print(f"apply failed: {type(err).__name__}: {err}", file=sys.stderr)
        return 2
    print(f"changed {len(changed)} route(s); {len(routes) - len(changed)} already in place")
    return 0


if __name__ == "__main__":
    sys.exit(main())
