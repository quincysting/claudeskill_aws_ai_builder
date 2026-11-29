"""Offline config helpers for AWS DMS full load + CDC into an S3 data lake; no AWS calls.

1. A selection rule of schema `%` and table `%` copies the source's system schemas into the lake: from
   MySQL that means `mysql/user/` (accounts and password hashes), `performance_schema/` and `sys/` next to
   the business data. `table_mapping` includes only the schemas you name and adds explicit exclude rules for
   the engine's system schemas. `lint_mapping` flags a mapping whose include or explicit rules select a system
   schema that no whole-schema exclude removes (`%` and `_` match like DMS, case-insensitive).
2. CDC to S3 appends change rows. `s3_target_settings` turns on `IncludeOpForFullLoad` (the I/U/D column on
   full-load rows too), a commit-time column, Parquet 2.0, the CDC batch interval and SSE-KMS when you pass a
   key ARN. `table_mapping` also adds a `dms_change_seq` column from the `$AR_H_CHANGE_SEQ` header, which
   orders changes committed in the same second. `current_state_view_sql` builds an Athena view with the latest
   row per key and without deleted keys: rows are ordered by the commit-time column, and the change sequence
   only breaks ties. Limits: an UPDATE that changes the key leaves the old key visible, and full-load rows
   have no change sequence, so on a timestamp tie a CDC row beats the full-load row (Athena sorts NULL last).

CLI (exit 0 ok, 1 lint found system schemas, 2 bad arguments or unreadable input):
  python dms_lake_config.py mapping --engine mysql --schemas loans          # --table-mappings JSON
  python dms_lake_config.py lint mapping.json --engine postgres
  python dms_lake_config.py s3-settings --kms-key-arn arn:aws:kms:REGION:111122223333:key/EXAMPLE
  python dms_lake_config.py view --database lake_db --table loans --keys accountnum

Python 3.10+, standard library only. Test: python -m pytest -q test_dms_lake_config.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

SYSTEM_SCHEMAS = {
    # A %/% selection copies mysql, performance_schema and sys from (Aurora) MySQL; information_schema and the
    # PostgreSQL catalogs are excluded too, whether or not DMS would skip them.
    "mysql": ("mysql", "performance_schema", "sys", "information_schema"),
    "postgres": ("pg_catalog", "information_schema", "pg_toast"),
}
OP_COLUMN = "op"  # what Glue calls the "Op" column DMS writes
TS_COLUMN = "dms_commit_ts"
SEQ_COLUMN = "dms_change_seq"
_IDENT = re.compile(r"^[A-Za-z0-9_-]{1,255}$")  # Glue names; also blocks quote injection into the SQL
_VIEW = re.compile(r"^[a-z0-9_]{1,255}$")  # Athena DDL names: lowercase, digits, underscore
_KMS_ARN = re.compile(r"^arn:aws[a-z-]*:kms:")  # aws, aws-cn, aws-us-gov partitions


def _engine(engine: str) -> tuple[str, ...]:
    try:
        return SYSTEM_SCHEMAS[engine]
    except KeyError:
        raise ValueError(f"engine must be one of {sorted(SYSTEM_SCHEMAS)}, got {engine!r}") from None


def _rule(rule_id: int, schema: str, table: str, action: str) -> dict[str, Any]:
    return {
        "rule-type": "selection",
        "rule-id": str(rule_id),
        "rule-name": f"{action}-{schema}-{table}".replace("%", "all"),
        "object-locator": {"schema-name": schema, "table-name": table},
        "rule-action": action,
        "filters": [],
    }


def _change_seq_rule(rule_id: int, schema: str, table: str) -> dict[str, Any]:
    return {
        "rule-type": "transformation",
        "rule-id": str(rule_id),
        "rule-name": f"add-{SEQ_COLUMN}-{schema}-{table}".replace("%", "all"),
        "rule-target": "column",
        "object-locator": {"schema-name": schema, "table-name": table},
        "rule-action": "add-column",
        "value": SEQ_COLUMN,
        "expression": "$AR_H_CHANGE_SEQ",
        "data-type": {"type": "string", "length": 50},
    }


def table_mapping(engine: str, schemas: list[str], tables: str = "%", change_seq: bool = True) -> dict[str, Any]:
    """Include only `schemas`, and exclude the engine's system schemas explicitly (defence in depth)."""
    system = _engine(engine)
    if not schemas:
        raise ValueError("name at least one schema to include")
    if len(set(schemas)) != len(schemas):
        raise ValueError(f"duplicate schemas in {schemas}: DMS rejects duplicate rule names")
    leaked = [s for s in schemas if s == "%" or s.lower() in system]
    if leaked:
        raise ValueError(f"refusing to include {leaked}: name business schemas, not '%' or system schemas")
    rules = [_rule(i, s, tables, "include") for i, s in enumerate(schemas, start=1)]
    rules += [_rule(len(rules) + i, s, "%", "exclude") for i, s in enumerate(system, start=1)]
    if change_seq:
        rules += [_change_seq_rule(len(rules) + i, s, tables) for i, s in enumerate(schemas, start=1)]
    return {"rules": rules}


def _like(pattern: str, name: str) -> bool:
    """DMS object-locator match: % = any run, _ = one character, case-insensitive."""
    regex = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern)
    return re.fullmatch(regex, name, re.IGNORECASE) is not None


def _selection(mapping: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(action, schema pattern, table pattern) per selection rule; ValueError on malformed rules."""
    rules = mapping.get("rules") if isinstance(mapping, dict) else None
    if not isinstance(rules, list):
        raise ValueError("a table mapping is an object with a list of rules")
    out = []
    for r in rules:
        if not isinstance(r, dict):
            raise ValueError(f"malformed rule: {r!r}")
        if r.get("rule-type") != "selection":
            continue
        locator = r.get("object-locator") or {}
        if not isinstance(locator, dict):
            raise ValueError(f"malformed selection rule {r.get('rule-id', '?')}: object-locator must be an object")
        action, schema, table = r.get("rule-action"), locator.get("schema-name"), locator.get("table-name", "%")
        if action not in ("include", "exclude", "explicit") or not isinstance(schema, str) or not schema                 or not isinstance(table, str):
            raise ValueError(f"malformed selection rule {r.get('rule-id', '?')}: {r}")
        out.append((action, schema, table))
    return out


def lint_mapping(mapping: dict[str, Any], engine: str) -> list[str]:
    """System schemas that an include/explicit rule matches and no whole-schema exclude rule removes."""
    rules = _selection(mapping)
    problems = []
    for schema in _engine(engine):
        selected = any(a in ("include", "explicit") and _like(s, schema) for a, s, _ in rules)
        excluded = any(a == "exclude" and _like(s, schema) and t == "%" for a, s, t in rules)
        if selected and not excluded:
            problems.append(f"system schema '{schema}' is selected and not excluded")
    return problems


def s3_target_settings(kms_key_arn: str = "", cdc_batch_seconds: int = 60) -> dict[str, Any]:
    """S3Settings for a lake target: Parquet, op + commit-time columns on every row, SSE-KMS when a key is given."""
    if cdc_batch_seconds < 1:
        raise ValueError("cdc_batch_seconds must be at least 1")
    settings: dict[str, Any] = {
        "DataFormat": "parquet",
        "ParquetVersion": "parquet-2-0",
        "IncludeOpForFullLoad": True,  # full-load rows get op=I, so every file has the same columns
        "TimestampColumnName": TS_COLUMN,  # commit time for CDC rows, load time for full-load rows
        "CdcMaxBatchInterval": cdc_batch_seconds,  # new rows reach Athena roughly this long after the commit
    }
    if kms_key_arn:
        if not _KMS_ARN.match(kms_key_arn):
            raise ValueError("kms_key_arn must be a KMS key ARN")
        settings |= {"EncryptionMode": "SSE_KMS", "ServerSideEncryptionKmsKeyId": kms_key_arn}
    return settings


def current_state_view_sql(
    database: str,
    table: str,
    keys: list[str],
    view: str = "",
    ts_column: str = TS_COLUMN,
    seq_column: str = SEQ_COLUMN,
) -> str:
    """Athena view: the latest row per primary key, without keys whose latest change is a delete.

    Needs the op and commit-time columns from s3_target_settings() on every row, and ideally the change
    sequence column from table_mapping() (pass seq_column="" if the task doesn't add it).
    """
    view = view or f"{table.lower()}_current"
    if not _VIEW.match(view):
        raise ValueError(f"invalid view name {view!r}: use lowercase letters, digits and underscores")
    for name in (database, table, ts_column, *keys, *([seq_column] if seq_column else [])):
        if not _IDENT.match(name):
            raise ValueError(f"invalid identifier {name!r}")
    if not keys:
        raise ValueError("at least one key column is required")
    partition = ", ".join(f'"{k}"' for k in keys)
    order = f'"{ts_column}" DESC' + (f', "{seq_column}" DESC' if seq_column else "")
    return (
        f'CREATE OR REPLACE VIEW "{database}"."{view}" AS\n'
        f"SELECT * FROM (\n"
        f"  SELECT t.*, row_number() OVER (PARTITION BY {partition} ORDER BY {order}) AS dms_rn\n"
        f'  FROM "{database}"."{table}" t\n'
        f")\n"
        f"WHERE dms_rn = 1 AND coalesce(\"{OP_COLUMN}\", 'I') <> 'D'"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Config helpers for DMS -> S3 data lakes.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mapping", help="table-mapping JSON that excludes system schemas")
    m.add_argument("--engine", required=True, choices=sorted(SYSTEM_SCHEMAS))
    m.add_argument("--schemas", nargs="+", required=True)
    m.add_argument("--tables", default="%")
    m.add_argument("--no-change-seq", action="store_true", help="don't add the dms_change_seq column")
    lint = sub.add_parser("lint", help="check an existing table-mapping JSON file")
    lint.add_argument("file")
    lint.add_argument("--engine", required=True, choices=sorted(SYSTEM_SCHEMAS))
    s3 = sub.add_parser("s3-settings", help="S3 target endpoint settings JSON")
    s3.add_argument("--kms-key-arn", default="")
    s3.add_argument("--cdc-batch-seconds", type=int, default=60)
    v = sub.add_parser("view", help="Athena current-state view over full load + CDC files")
    v.add_argument("--database", required=True)
    v.add_argument("--table", required=True)
    v.add_argument("--keys", nargs="+", required=True)
    v.add_argument("--view", default="")
    v.add_argument("--seq-column", default=SEQ_COLUMN, help='"" if the task has no change-sequence column')
    args = parser.parse_args(argv)

    try:
        if args.cmd == "mapping":
            print(json.dumps(table_mapping(args.engine, args.schemas, args.tables, not args.no_change_seq), indent=2))
        elif args.cmd == "lint":
            with open(args.file, encoding="utf-8") as f:
                problems = lint_mapping(json.load(f), args.engine)
            print("\n".join(problems) or "ok: no system schemas selected")
            return 1 if problems else 0
        elif args.cmd == "s3-settings":
            print(json.dumps(s3_target_settings(args.kms_key_arn, args.cdc_batch_seconds), indent=2))
        else:
            print(current_state_view_sql(args.database, args.table, args.keys, args.view, seq_column=args.seq_column))
    except (ValueError, OSError) as exc:  # JSONDecodeError is a ValueError; a missing file is an OSError
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
