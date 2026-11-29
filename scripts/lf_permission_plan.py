"""Lake Formation permissions as code: plan, audit and apply grants from a JSON spec.

Console grants drift and nobody can review them. Keep the intended grants in a spec, diff it against
ListPermissions, and list who can read sensitive columns or re-grant them.

- `validate`: spec mistakes caught before any API call (grants to IAM_ALLOWED_PRINCIPALS, a grantable
  permission that isn't granted, column filters on anything but SELECT on a table, database permissions on a
  table, the same grant listed twice with different grant options).
- `desired` / `actual`: the spec and a ListPermissions response as comparable Perm tuples. SELECT on a table
  and SELECT on all columns (TableWithColumns + ColumnWildcard) are the same key; ALL hides the permissions
  ListPermissions lists next to it.
- `plan`: (missing, extra). Extra covers only the spec's principals, so admins and other teams are left alone.
- `audit`: IAM_ALLOWED_PRINCIPALS grants, readers of sensitive columns (column grants, TableWildcard SELECT,
  ALL on a table), every grant option, and each LF-Tag policy, data cell filter or data location grant, which
  it can't resolve to columns (`unaudited`), so those never pass as "no findings".
- `entries` / `apply`: BatchGrantPermissions entries, sent 20 per call. apply only grants; revokes stay a
  reviewed manual step. A batch that raises is reported for its entries and later batches still go out.

Spec (see fixtures/lf_permission_plan/lake_spec.example.json):
  {"grants": [{"principal": "arn:aws:iam::111122223333:role/Analysts", "database": "finance-db",
               "table": "loans", "permissions": ["SELECT"], "grantable": [],
               "columns": ["name"]}],            # or "excluded_columns": [...]; omit both for all columns
   "sensitive_columns": {"finance-db.loans": ["accountnum"]}}

CLI (exit 0 in sync or no findings, 1 drift, findings or entry failures, 2 bad spec, unreadable input or a
failed AWS call):
  aws lakeformation list-permissions > current.json      # the whole listing, every page
  python lf_permission_plan.py plan  --spec spec.json --current current.json
  python lf_permission_plan.py audit --current current.json --spec spec.json
  python lf_permission_plan.py entries --spec spec.json --catalog-id 111122223333
  python lf_permission_plan.py apply --spec spec.json            # dry run; add --yes to call the API

Python 3.10+, standard library; `apply --yes` imports boto3. Test: python -m pytest -q test_lf_permission_plan.py
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Iterable, NamedTuple

IAM_ALLOWED = "IAM_ALLOWED_PRINCIPALS"
DB_PERMS = {"ALL", "ALTER", "CREATE_TABLE", "DESCRIBE", "DROP"}
TABLE_PERMS = {"ALL", "ALTER", "DELETE", "DESCRIBE", "DROP", "INSERT", "SELECT"}
BATCH_LIMIT = 20  # BatchGrantPermissions takes up to 20 entries per call


class Perm(NamedTuple):
    principal: str
    resource: tuple  # ("db", db) | ("table", db, tbl) | ("cols", db, tbl, columns, excluded)
    permission: str
    grantable: bool


def _cols(values: Iterable[str] | None) -> tuple[str, ...]:
    return tuple(sorted({v.lower() for v in values or ()}))


def _key(database: str, table: str | None, perm: str, columns=None, excluded=None) -> tuple:
    """Normalise a resource. SELECT on a whole table is the same grant as SELECT on all columns."""
    database, table = database.lower(), table.lower() if table else table  # the Data Catalog lowercases names
    if table is None:
        return ("db", database)
    if perm == "SELECT":
        if columns:
            return ("cols", database, table, _cols(columns), ())
        return ("cols", database, table, ("*",), _cols(excluded))
    return ("table", database, table)


def validate(spec: dict[str, Any]) -> list[str]:
    """Problems that would make a grant wrong or fail. Empty list = OK."""
    if not isinstance(spec, dict) or not isinstance(spec.get("grants", []), list):
        return ["spec must be an object with a list of grants"]
    problems = []
    for i, g in enumerate(spec.get("grants", [])):
        where = f"grants[{i}]"
        if not isinstance(g, dict):
            problems.append(f"{where}: must be an object")
            continue
        perms, grantable = set(g.get("permissions") or []), set(g.get("grantable") or [])
        if not g.get("principal") or not g.get("database") or not perms:
            problems.append(f"{where}: principal, database and permissions are required")
            continue
        if g["principal"] == IAM_ALLOWED:
            problems.append(f"{where}: granting to {IAM_ALLOWED} hands access back to plain IAM policies")
        allowed = TABLE_PERMS if g.get("table") else DB_PERMS
        if perms - allowed:
            problems.append(f"{where}: {sorted(perms - allowed)} not valid on a {'table' if g.get('table') else 'database'}")
        if not grantable <= perms:
            problems.append(f"{where}: grantable {sorted(grantable - perms)} not in permissions")
        if g.get("columns") and g.get("excluded_columns"):
            problems.append(f"{where}: use columns or excluded_columns, not both")
        if (g.get("columns") or g.get("excluded_columns")) and (perms != {"SELECT"} or not g.get("table")):
            problems.append(f"{where}: column filters only apply to SELECT on a table")
    if not problems:
        seen: dict[tuple, bool] = {}
        for perm in desired(spec):
            k = (perm.principal, perm.resource, perm.permission)
            if seen.setdefault(k, perm.grantable) != perm.grantable:
                problems.append(f"{perm.principal} {perm.permission} on {_fmt(perm.resource)}: "
                                "listed twice with different grant option")
    return problems


def desired(spec: dict[str, Any]) -> set[Perm]:
    out = set()
    for g in spec.get("grants", []):
        grantable = set(g.get("grantable") or [])
        for p in g["permissions"]:
            key = _key(g["database"], g.get("table"), p, g.get("columns"), g.get("excluded_columns"))
            out.add(Perm(g["principal"], key, p, p in grantable))
    return out


def actual(listing: dict[str, Any]) -> set[Perm]:
    """Flatten a ListPermissions response (PrincipalResourcePermissions)."""
    out = set()
    for row in listing.get("PrincipalResourcePermissions", []):
        principal = row["Principal"]["DataLakePrincipalIdentifier"]
        res = row["Resource"]
        perms = set(row.get("Permissions", []))
        grantable = set(row.get("PermissionsWithGrantOption", []))
        if "ALL" in perms:  # ListPermissions lists ALL together with the permissions it implies
            perms = {"ALL"}
        if "ALL" in grantable:
            grantable = {"ALL"}
        for p in perms | grantable:
            if "Database" in res:
                key = _key(res["Database"]["Name"], None, p)
            elif "Table" in res:
                t = res["Table"]
                key = _key(t["DatabaseName"], t.get("Name") or "*", p)  # TableWildcard -> "*"
            elif "TableWithColumns" in res:
                t = res["TableWithColumns"]
                wildcard = t.get("ColumnWildcard")
                key = _key(t["DatabaseName"], t["Name"], p, None if wildcard is not None else t.get("ColumnNames"),
                           (wildcard or {}).get("ExcludedColumnNames"))
            else:
                continue  # LF-Tag policies, data cell filters, data locations: see unaudited()
            out.add(Perm(principal, key, p, p in grantable))
    return out


AUDITED = ("Database", "Table", "TableWithColumns")


def unaudited(listing: dict[str, Any]) -> list[str]:
    """Grants on resources this tool can't resolve to columns (LF-Tag policies, data cell filters, data
    locations, catalogs). A tag policy can reach any sensitive table, so audit reports each one instead of
    passing it silently."""
    out = []
    for row in listing.get("PrincipalResourcePermissions", []):
        res = row["Resource"]
        if any(k in res for k in AUDITED):
            continue
        kind = next(iter(res), "unknown resource")
        perms = sorted(set(row.get("Permissions", [])) | set(row.get("PermissionsWithGrantOption", [])))
        grant = " (grantable)" if row.get("PermissionsWithGrantOption") else ""
        out.append(f"{row['Principal']['DataLakePrincipalIdentifier']} holds {perms}{grant} through {kind}: "
                   "not audited here; resolve the tag expression or filter by hand")
    return out


def plan(spec: dict[str, Any], listing: dict[str, Any]) -> tuple[list[Perm], list[Perm]]:
    """(missing, extra). Extra only covers principals named in the spec, so other teams' grants are left alone."""
    want, have = desired(spec), actual(listing)
    principals = {p.principal for p in want}
    missing = sorted(want - have)
    extra = sorted(p for p in have - want if p.principal in principals)
    return missing, extra


def _visible(resource: tuple, sensitive: list[str]) -> list[str]:
    cols = {c.lower() for c in sensitive}
    if resource[0] == "table":  # ALL (Super) on a table reads every column
        return sorted(cols)
    _, _, _, columns, excluded = resource
    return sorted(cols - set(excluded) if columns == ("*",) else cols & set(columns))


def _sensitive_tables(resource: tuple, sensitive_columns: dict[str, list[str]]) -> list[tuple[str, list[str]]]:
    """(db.table, sensitive columns) the resource covers; a '*' table (TableWildcard) covers the whole database."""
    db, table = resource[1], resource[2]
    return [(name, cols) for name, cols in sorted(sensitive_columns.items())
            if name.lower() == f"{db}.{table}" or (table == "*" and name.lower().startswith(f"{db}."))]


def audit(listing: dict[str, Any], sensitive_columns: dict[str, list[str]]) -> list[str]:
    """IAMAllowedPrincipals grants, readers of sensitive columns, and every grant option (who can re-grant what)."""
    findings = []
    for p in sorted(actual(listing)):
        if p.principal == IAM_ALLOWED:
            findings.append(f"{IAM_ALLOWED} holds {p.permission} on {_fmt(p.resource)}: IAM policies alone grant access")
            continue
        reads = (p.resource[0] == "cols") or (p.resource[0] == "table" and p.permission == "ALL")
        flagged = False
        for name, cols in _sensitive_tables(p.resource, sensitive_columns) if reads and len(p.resource) > 2 else []:
            visible = _visible(p.resource, cols)
            if visible:
                flagged = True
                findings.append(f"{p.principal} can SELECT sensitive {visible} in {name}"
                                + (" and can grant it on" if p.grantable else ""))
        if p.grantable and not flagged:
            findings.append(f"{p.principal} can grant {p.permission} on {_fmt(p.resource)}")
    return findings + unaudited(listing)


def _fmt(resource: tuple) -> str:
    if resource[0] == "db":
        return f"database {resource[1]}"
    if resource[0] == "table":
        return f"table {resource[1]}.{resource[2]}"
    cols = "all columns" if resource[3] == ("*",) else f"columns {list(resource[3])}"
    return f"{resource[1]}.{resource[2]} ({cols}{f' except {list(resource[4])}' if resource[4] else ''})"


def entries(spec: dict[str, Any], catalog_id: str = "") -> list[dict[str, Any]]:
    """BatchGrantPermissions entries, one per spec grant."""
    out = []
    for i, g in enumerate(spec["grants"]):
        cat = {"CatalogId": catalog_id} if catalog_id else {}
        if not g.get("table"):
            resource = {"Database": {**cat, "Name": g["database"]}}
        elif g.get("columns") or g.get("excluded_columns"):
            cols = ({"ColumnNames": g["columns"]} if g.get("columns")
                    else {"ColumnWildcard": {"ExcludedColumnNames": g["excluded_columns"]}})
            resource = {"TableWithColumns": {**cat, "DatabaseName": g["database"], "Name": g["table"], **cols}}
        else:
            resource = {"Table": {**cat, "DatabaseName": g["database"], "Name": g["table"]}}
        out.append({"Id": str(i), "Principal": {"DataLakePrincipalIdentifier": g["principal"]},
                    "Resource": resource, "Permissions": g["permissions"],
                    "PermissionsWithGrantOption": g.get("grantable") or []})
    return out


def apply(spec: dict[str, Any], lf=None, catalog_id: str = "") -> list[dict[str, Any]]:
    """Grant every spec entry (granting an existing permission again is a no-op). Returns the failures; an entry
    whose batch raised carries "Raised": True."""
    if lf is None:
        import boto3
        lf = boto3.client("lakeformation")
    batch, failures = entries(spec, catalog_id), []
    for start in range(0, len(batch), BATCH_LIMIT):
        kwargs: dict[str, Any] = {"Entries": batch[start:start + BATCH_LIMIT]}
        if catalog_id:
            kwargs["CatalogId"] = catalog_id
        try:
            failures += lf.batch_grant_permissions(**kwargs).get("Failures", [])
        except Exception as exc:  # keep going: report this batch as failed, keep earlier results
            failures += [{"RequestEntry": {"Id": e["Id"]}, "Raised": True,
                          "Error": {"ErrorCode": type(exc).__name__, "ErrorMessage": str(exc)}}
                         for e in kwargs["Entries"]]
    return failures


def _load(path: str) -> dict[str, Any]:
    with open(path, "rb") as f:
        raw = f.read()
    # Windows PowerShell 5 `aws ... > file.json` writes UTF-16 with a BOM
    data = json.loads(raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _line(tag: str, p: Perm) -> str:
    return f"{tag}  {p.principal} {p.permission}{' (grantable)' if p.grantable else ''} on {_fmt(p.resource)}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lake Formation permissions as code.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("entries", "plan", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--spec", required=True)
        p.add_argument("--catalog-id", default="")
        if name == "plan":
            p.add_argument("--current", required=True, help="aws lakeformation list-permissions output")
        if name == "apply":
            p.add_argument("--yes", action="store_true", help="really call batch_grant_permissions")
    a = sub.add_parser("audit")
    a.add_argument("--current", required=True)
    a.add_argument("--spec", help="takes sensitive_columns from this spec")
    args = ap.parse_args(argv)

    try:
        spec = _load(args.spec) if args.spec else {}
        problems = validate(spec)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 2
        if args.cmd == "entries":
            print(json.dumps(entries(spec, args.catalog_id), indent=2))
        elif args.cmd == "plan":
            missing, extra = plan(spec, _load(args.current))
            for p in missing:
                print(_line("GRANT", p))
            for p in extra:
                print(_line("EXTRA", p))
            print("in sync" if not (missing or extra) else f"{len(missing)} to grant, {len(extra)} extra")
            return 1 if missing or extra else 0
        elif args.cmd == "audit":
            findings = audit(_load(args.current), spec.get("sensitive_columns", {}))
            print("\n".join(findings) or "no findings")
            return 1 if findings else 0
        else:
            if not args.yes:
                print(json.dumps(entries(spec, args.catalog_id), indent=2))
                print("dry run: add --yes to grant", file=sys.stderr)
                return 0
            failures = apply(spec, catalog_id=args.catalog_id)
            print(json.dumps(failures, indent=2) if failures else "granted")
            if any(f.get("Raised") for f in failures):
                return 2
            return 1 if failures else 0
    except Exception as exc:  # bad JSON, a malformed listing, a missing file, AWS errors: all exit 2
        print(f"error: {exc!r}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
