"""ECS task definitions offline: make a new revision, review it, and check run-task subnets. Typical uses:
point a new revision of the same family at a DAX cluster, and make sure a task that gets a public IP can't
land in a private subnet, where the IP doesn't route.

All three commands work on JSON you exported with the AWS CLI or the console; nothing calls AWS.

- `new_revision_payload(doc, env, container=None)`: describe-task-definition output (with or without the
  `taskDefinition` wrapper and `--include TAGS`) -> a register-task-definition payload with environment
  variables set or added. Drops the fields only describe returns (taskDefinitionArn, revision, status,
  requiresAttributes, compatibilities, registeredAt, registeredBy, deregisteredAt). The input isn't modified.
- `lint(doc)`: findings per container. error `dax.bad_endpoint` (an env value that looks like a DAX endpoint
  but doesn't parse as dax(s)://<cluster>.<id>.dax-clusters.<region>.amazonaws.com[:port]); warn
  `dax.plaintext`, `dax.port_mismatch` (daxs:// goes with 9111, dax:// with 8111), `env.secret_like` (a
  variable named like a secret: use `secrets`), `image.mutable_tag` (`:latest` or untagged),
  `logs.missing`, `iam.shared_role` (task role == execution role).
- `classify_subnets(subnets, route_tables)` + `lint_run_network(public, use, assign_public_ip)`: which subnets
  are public (an explicit association wins, else the VPC's main table; public means an active 0.0.0.0/0 route
  to an igw-), and error `net.public_ip_private_subnet` when a public IP is asked for with any private subnet
  in the list, since ECS may place the task there and the IP won't route.

    aws ecs describe-task-definition --task-definition web-app --include TAGS > td.json
    python ecs_taskdef.py revise td.json --set CACHE_ENDPOINT=daxs://app-cache.abc123.dax-clusters.us-east-1.amazonaws.com -o new.json
    aws ecs register-task-definition --cli-input-json file://new.json
    python ecs_taskdef.py lint td.json
    aws ec2 describe-subnets --filters Name=vpc-id,Values=vpc-0abc > subnets.json
    aws ec2 describe-route-tables --filters Name=vpc-id,Values=vpc-0abc > rts.json
    python ecs_taskdef.py network --subnets subnets.json --route-tables rts.json --use subnet-0aaa,subnet-0bbb --public-ip

Findings go to stderr, so `revise ... > new.json` stays valid JSON; `revise` writes the payload even when its
lint finds errors. Input may be UTF-8 (with or without a BOM) or the UTF-16 that PowerShell 5 `>` writes.
Exit codes: 0 clean or warnings only, 1 error findings, 2 bad arguments or unreadable input (including a subnet
whose route table isn't in the input). Python 3.10+, standard library only. Test: python -m pytest -q
test_ecs_taskdef.py
"""

from __future__ import annotations

import argparse
import codecs
import copy
import json
import re
import sys
from dataclasses import dataclass

# Fields describe-task-definition returns that register-task-definition rejects.
READ_ONLY_KEYS = (
    "taskDefinitionArn", "revision", "status", "requiresAttributes",
    "compatibilities", "registeredAt", "registeredBy", "deregisteredAt",
)
# Cluster discovery endpoint: dax(s)://<name>.<id>.dax-clusters.<region>.amazonaws.com[.cn][:port]
DAX_RE = re.compile(
    r"^(daxs?)://([a-z][a-z0-9-]*)\.([a-z0-9]+)\.dax-clusters\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?(?::(\d+))?$"
)
# whole underscore-separated words only: DB_PASSWORD yes, BYPASS_CACHE / MAX_TOKENS no
SECRET_NAME_RE = re.compile(r"(^|_)(PASS(WORD|WD)?|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY)(_|$)", re.I)


@dataclass(frozen=True)
class Finding:
    severity: str  # "error" | "warn"
    code: str
    message: str


class InputError(ValueError):
    pass


def unwrap(doc: dict) -> dict:
    """Accept a raw taskDefinition or the {"taskDefinition": {...}} describe wrapper."""
    if not isinstance(doc, dict):
        raise InputError("expected a JSON object")
    td = doc.get("taskDefinition", doc)
    if not isinstance(td, dict) or not isinstance(td.get("containerDefinitions"), list):
        raise InputError("not a task definition (no containerDefinitions list)")
    if not td["containerDefinitions"]:  # nothing to check is not the same as clean
        raise InputError("containerDefinitions is empty")
    if not all(isinstance(c, dict) for c in td["containerDefinitions"]):
        raise InputError("containerDefinitions must be a list of objects")
    return td


def _env(c: dict) -> list[dict]:
    env = c.get("environment") or []
    if not isinstance(env, list) or not all(isinstance(e, dict) and isinstance(e.get("name"), str) for e in env):
        raise InputError(f"container {c.get('name')!r}: environment must be a list of {{name, value}} objects")
    return env


def pick_container(td: dict, name: str | None) -> dict:
    containers = td["containerDefinitions"]
    if name:
        for c in containers:
            if c.get("name") == name:
                return c
        raise InputError(f"container {name!r} not found")
    if len(containers) != 1:
        raise InputError("several containers: pass --container")
    return containers[0]


def new_revision_payload(doc: dict, env: dict[str, str], container: str | None = None) -> dict:
    """Return a register-task-definition payload; the input is not modified."""
    td = copy.deepcopy(unwrap(doc))
    if doc.get("tags") and not td.get("tags"):  # describe --include TAGS puts tags beside taskDefinition
        td["tags"] = copy.deepcopy(doc["tags"])
    for key in READ_ONLY_KEYS:
        td.pop(key, None)
    target = pick_container(td, container)
    current = _env(target)
    names = {e["name"] for e in current}
    target["environment"] = [
        {"name": e["name"], "value": env.get(e["name"], e.get("value", ""))} for e in current
    ] + [{"name": k, "value": v} for k, v in env.items() if k not in names]
    return td


def parse_dax_endpoint(url: str) -> dict | None:
    m = DAX_RE.match(url.strip())
    if not m:
        return None
    scheme, cluster, cid, region, port = m.groups()
    return {"tls": scheme == "daxs", "cluster": cluster, "id": cid, "region": region,
            "port": int(port) if port else (9111 if scheme == "daxs" else 8111)}


def _looks_like_dax(value: str) -> bool:
    v = value.strip().lower()
    return v.startswith(("dax://", "daxs://")) or ".dax-clusters." in v


def _dax_findings(name: str, key: str, value: str) -> list[Finding]:
    ep = parse_dax_endpoint(value)
    if ep is None:
        return [Finding("error", "dax.bad_endpoint", f"{name}: {key}={value!r} is not a "
                        "dax(s)://<cluster>.<id>.dax-clusters.<region>.amazonaws.com endpoint")]
    out = []
    if not ep["tls"]:
        out.append(Finding("warn", "dax.plaintext", f"{name}: {key} uses dax:// (unencrypted, 8111); a cluster "
                                                    "with encryption in transit needs daxs:// (9111)"))
    if ep["port"] != (9111 if ep["tls"] else 8111):
        out.append(Finding("warn", "dax.port_mismatch", f"{name}: {key} has port {ep['port']} with "
                           f"{'daxs' if ep['tls'] else 'dax'}:// (expected {9111 if ep['tls'] else 8111})"))
    return out


def lint(doc: dict) -> list[Finding]:
    td = unwrap(doc)
    out: list[Finding] = []
    for c in td["containerDefinitions"]:
        name = c.get("name", "?")
        env = {e["name"]: str(e.get("value", "")) for e in _env(c)}
        for k, v in env.items():
            if _looks_like_dax(v):
                out += _dax_findings(name, k, v)
            if SECRET_NAME_RE.search(k):
                out.append(Finding("warn", "env.secret_like",
                                   f"{name}: env var {k} looks secret; use 'secrets' (Secrets Manager/SSM) instead"))
        image = str(c.get("image") or "")
        tag = image.rsplit(":", 1)[1] if ":" in image.rsplit("/", 1)[-1] else ""
        if "@sha256:" not in image and tag in ("", "latest"):
            out.append(Finding("warn", "image.mutable_tag", f"{name}: image {image!r} uses a mutable tag"))
        if not c.get("logConfiguration"):
            out.append(Finding("warn", "logs.missing", f"{name}: no logConfiguration"))
    if td.get("taskRoleArn") and td.get("taskRoleArn") == td.get("executionRoleArn"):
        out.append(Finding("warn", "iam.shared_role",
                           "taskRoleArn == executionRoleArn: app code gets the image-pull and log rights, and the "
                           "agent gets the app's"))
    return out


def classify_subnets(subnets_doc: dict, route_tables_doc: dict) -> dict[str, bool | None]:
    """Map subnet id -> True if its effective route table sends 0.0.0.0/0 to an active IGW route.

    None = unknown (no explicit association and the VPC's main table is not in the input).
    """
    def is_public(rt: dict) -> bool:
        return any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State", "active") == "active"
                   and str(r.get("GatewayId", "")).startswith("igw-") for r in rt.get("Routes", []))

    explicit: dict[str, bool] = {}
    main_by_vpc: dict[str, bool] = {}
    try:
        for rt in route_tables_doc["RouteTables"]:
            for assoc in rt.get("Associations", []):
                if assoc.get("Main"):
                    main_by_vpc[rt["VpcId"]] = is_public(rt)
                elif assoc.get("SubnetId"):
                    explicit[assoc["SubnetId"]] = is_public(rt)
        return {s["SubnetId"]: explicit.get(s["SubnetId"], main_by_vpc.get(s["VpcId"]))
                for s in subnets_doc["Subnets"]}
    except (KeyError, TypeError, AttributeError) as exc:
        raise InputError(f"expected describe-subnets / describe-route-tables output ({exc!r})") from exc


def lint_run_network(public: dict[str, bool | None], use: list[str], assign_public_ip: bool) -> list[Finding]:
    if not use:
        raise InputError("no subnets given")
    unknown = [s for s in use if s not in public]
    if unknown:
        raise InputError(f"unknown subnets: {', '.join(unknown)}")
    unclassified = [s for s in use if public[s] is None]
    if unclassified:
        raise InputError(f"main route table missing for {', '.join(unclassified)}; export all route tables of the VPC")
    private = [s for s in use if not public[s]]
    out: list[Finding] = []
    if assign_public_ip and private:
        out.append(Finding("error", "net.public_ip_private_subnet",
                           f"public IP requested but {', '.join(private)} is private: ECS may place the task there "
                           "and the public IP will not route; use only public subnets (or an ALB)"))
    if not assign_public_ip and len(private) < len(use):
        out.append(Finding("warn", "net.public_subnet_no_ip",
                           "public subnet without a public IP: the task can't reach ECR or other AWS services "
                           "unless VPC endpoints exist"))
    return out


def _load(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            raw = f.read()
        # PowerShell 5 `aws ... > file.json` writes UTF-16 with a BOM
        enc = "utf-16" if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else "utf-8-sig"
        return json.loads(raw.decode(enc))
    except (OSError, ValueError, RecursionError) as exc:  # ValueError: bad JSON, bad encoding, a huge int
        raise InputError(f"{path}: {exc}") from exc


def _report(findings: list[Finding]) -> int:
    # stderr, so `revise ... > new.json` stays pure JSON
    for f in findings:
        print(f"[{f.severity}] {f.code}: {f.message}", file=sys.stderr)
    print(f"{len(findings)} finding(s)", file=sys.stderr)
    return 1 if any(f.severity == "error" for f in findings) else 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ECS task definitions offline: revise, lint, check run-task subnets")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("revise", help="describe-task-definition JSON -> register-task-definition payload")
    r.add_argument("taskdef")
    r.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="repeatable")
    r.add_argument("--container", help="required when the task has several containers")
    r.add_argument("-o", "--out", help="write the payload here instead of stdout")
    li = sub.add_parser("lint", help="review a task definition")
    li.add_argument("taskdef")
    n = sub.add_parser("network", help="are these run-task subnets public?")
    n.add_argument("--subnets", required=True, help="describe-subnets output")
    n.add_argument("--route-tables", required=True, help="describe-route-tables output, the VPC's main table included")
    n.add_argument("--use", required=True, help="comma-separated subnet ids")
    n.add_argument("--public-ip", action="store_true", help="the task gets assignPublicIp=ENABLED")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "revise":
            pairs = [s.split("=", 1) for s in args.set]
            if any(len(x) != 2 or not x[0] for x in pairs):
                raise InputError("--set expects NAME=VALUE")
            payload = new_revision_payload(_load(args.taskdef), dict(pairs), args.container)
            text = json.dumps(payload, indent=1)
            if args.out:
                try:
                    with open(args.out, "w", encoding="utf-8") as f:
                        f.write(text)
                except OSError as exc:
                    raise InputError(f"{args.out}: {exc}") from exc
            else:
                print(text)
            return _report(lint(payload))
        if args.cmd == "lint":
            return _report(lint(_load(args.taskdef)))
        public = classify_subnets(_load(args.subnets), _load(args.route_tables))
        for sid, pub in public.items():
            print(f"{sid}: {'unknown' if pub is None else 'public' if pub else 'private'}")
        use = [s.strip() for s in args.use.split(",") if s.strip()]
        return _report(lint_run_network(public, use, args.public_ip))
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
