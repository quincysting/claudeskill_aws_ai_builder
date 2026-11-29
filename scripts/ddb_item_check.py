#!/usr/bin/env python3
"""Check a hand-made DynamoDB item against the table's keys and the items code already reads.

A row added by hand (console Create item, put-item) to a table that code already reads goes wrong quietly.
A sort key holding a sentinel that every row shares (end_date = "null") is stored fine under another value
("NULL") but never found by a reader that asks for the sentinel. A score stored as N, where the code reads
item['score']['S'], raises KeyError in the function, and API Gateway turns that into a 502.

- `check(typed, keys, samples, existing)`: findings for a typed item: a missing, mistyped or empty key
  (key.missing, key.type, key.empty); a key value that differs from the one every scanned item shares
  (key.value, a warning); an attribute stored as another type than the scanned items use (attr.type); an
  AttributeValue DynamoDB would reject (value.invalid: {"S": 650}, {"NULL": false}, an empty set, {"N": "nan"});
  an attribute every scanned item has (attr.missing); a key already among the scanned items (key.exists; the
  condition expression is the real guard); the string 'null' used as a key (key.null_string).
- `build(item, keys, samples)`: plain JSON -> AttributeValue JSON, using the types the scanned items use
  ("650" stays S when the table stores it as S).
- `put_item_command(table, keys)`: a put-item with attribute_not_exists on the partition key through a
  #placeholder, since names such as `uuid` are reserved words.
- `key_schema(describe_table)`, `sample_types(items)`, `valid_number(text)`: the helpers.

CLI. Inputs: --table is `aws dynamodb describe-table --table-name T` output; --items is
`aws dynamodb scan --table-name T --max-items 50` output (optional, but without it types and shared key values
aren't checked); the item is plain JSON ({"pk": "a", "sk": "null", "score": "650"}) or already typed.
    python ddb_item_check.py check new.json --table table.json --items items.json --strict
    python ddb_item_check.py build new.json --table table.json --items items.json > item.json
JSON files may be UTF-8 or UTF-16 (Windows PowerShell 5.1 `>` output). Findings go to stderr; `build` prints the
typed item on stdout and the suggested put-item command on stderr.

Exit codes: 0 ok (warnings allowed), 1 errors (or warnings with --strict), 2 bad arguments or input.
Python 3.10+, standard library only. Test: python -m pytest -q test_ddb_item_check.py
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from decimal import Decimal
from dataclasses import dataclass
from typing import Any, Sequence

TYPE_KEYS = {"S", "N", "B", "BOOL", "NULL", "M", "L", "SS", "NS", "BS"}
NUMBER = re.compile(r"[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")


def valid_number(text: Any) -> bool:
    """DynamoDB N: decimal text, at most 38 significant digits, magnitude 1E-130 .. 9.99..E+125 (or 0)."""
    if not isinstance(text, str) or not NUMBER.fullmatch(text):
        return False
    d = Decimal(text)
    if d == 0:
        return True
    digits = "".join(map(str, d.as_tuple().digits)).strip("0")  # not normalize(): it rounds to 28 digits
    return len(digits) <= 38 and -130 <= d.adjusted() <= 125


class InputError(ValueError):
    """Bad user input (exit code 2)."""


@dataclass(frozen=True)
class Finding:
    level: str  # error | warn | info
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.level.upper()} {self.code}: {self.message}"


def _is_typed(value: Any) -> bool:
    return isinstance(value, dict) and len(value) == 1 and next(iter(value)) in TYPE_KEYS


def type_of(av: dict) -> str:
    return next(iter(av))


def invalid_reason(av: dict) -> str | None:
    """Why DynamoDB would reject this AttributeValue (None if it looks valid)."""
    t, v = type_of(av), av[type_of(av)]
    if t in ("S", "B"):
        return None if isinstance(v, str) else f"{t} value must be a string"
    if t == "N":
        return None if valid_number(v) else "N value must be a numeric string within DynamoDB's range"
    if t == "BOOL":
        return None if isinstance(v, bool) else "BOOL value must be true/false"
    if t == "NULL":
        return None if v is True else "NULL value must be true"
    if t in ("SS", "BS", "NS"):
        if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v) or len(set(v)) != len(v):
            return f"{t} must be a non-empty list of unique strings"
        if t == "NS" and not all(valid_number(x) for x in v):
            return "NS members must be numeric strings"
        return None
    if t == "L":
        return None if isinstance(v, list) and all(_is_typed(x) and not invalid_reason(x) for x in v) \
            else "L must be a list of valid AttributeValues"
    return None if isinstance(v, dict) and all(_is_typed(x) and not invalid_reason(x) for x in v.values()) \
        else "M must map names to valid AttributeValues"


def key_schema(table_doc: dict) -> dict[str, tuple[str, str]]:
    """{attribute: (HASH|RANGE, S|N|B)} from describe-table output."""
    table = table_doc.get("Table", table_doc) if isinstance(table_doc, dict) else None
    if not isinstance(table, dict) or not isinstance(table.get("KeySchema"), list):
        raise InputError("expected describe-table JSON with Table.KeySchema")
    types = {d.get("AttributeName"): d.get("AttributeType") for d in table.get("AttributeDefinitions") or []
             if isinstance(d, dict)}
    out: dict[str, tuple[str, str]] = {}
    for k in table["KeySchema"]:
        if not isinstance(k, dict) or k.get("AttributeName") not in types:
            raise InputError(f"key {k!r} has no AttributeDefinitions entry")
        role, kind = k.get("KeyType", "HASH"), types[k["AttributeName"]]
        if role not in ("HASH", "RANGE") or kind not in ("S", "N", "B"):
            raise InputError(f"key {k['AttributeName']!r}: KeyType must be HASH/RANGE and type S/N/B")
        out[k["AttributeName"]] = (role, str(kind))
    if [r for r, _ in out.values()].count("HASH") != 1:
        raise InputError("KeySchema must have exactly one HASH key")
    return out


def sample_types(items: Sequence[dict]) -> dict[str, Counter]:
    """attribute -> Counter of AttributeValue types seen in scanned items."""
    seen: dict[str, Counter] = {}
    for item in items:
        if not isinstance(item, dict):
            raise InputError(f"scanned item must be an object, got {item!r}")
        for name, av in item.items():
            if not _is_typed(av):
                raise InputError(f"scanned item attribute {name!r} is not an AttributeValue: {av!r}")
            seen.setdefault(name, Counter())[type_of(av)] += 1
    return seen


def to_attribute_value(value: Any, want: str | None = None) -> dict:
    """Plain JSON value -> AttributeValue. `want` (S/N) is the type the table already uses.

    A value that cannot take the wanted type keeps its natural type, so `check` reports the mismatch.
    """
    if _is_typed(value):
        return value
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if number:  # ints as-is (no float() overflow); integral floats without ".0"
        text = str(value) if isinstance(value, int) else (str(int(value)) if value.is_integer() else repr(value))
        return {"S": text} if want == "S" else {"N": text}
    if want == "N" and valid_number(value):
        return {"N": value}
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, list):
        return {"L": [to_attribute_value(v) for v in value]}
    if isinstance(value, dict):
        return {"M": {k: to_attribute_value(v) for k, v in value.items()}}
    raise InputError(f"unsupported value {value!r}")


def build(item: dict, keys: dict[str, tuple[str, str]], samples: dict[str, Counter]) -> dict:
    if not isinstance(item, dict) or not item:
        raise InputError("item must be a non-empty JSON object")
    out = {}
    for name, value in item.items():
        want = keys[name][1] if name in keys else (samples[name].most_common(1)[0][0] if name in samples else None)
        out[name] = to_attribute_value(value, want if want in ("S", "N") else None)
    return out


def _shared_value(name: str, existing: Sequence[dict]) -> dict | None:
    values = [e.get(name) for e in existing]
    return values[0] if len(values) > 1 and all(v == values[0] for v in values) else None


def check(typed: dict, keys: dict[str, tuple[str, str]], samples: dict[str, Counter],
          existing: Sequence[dict] = ()) -> list[Finding]:
    findings: list[Finding] = []
    for name, av in typed.items():
        reason = invalid_reason(av)
        if reason:
            findings.append(Finding("error", "value.invalid", f"{name!r}: {reason} (got {av!r})"))
    for name, (role, want) in keys.items():
        if name not in typed:
            findings.append(Finding("error", "key.missing", f"{role} key {name!r} is required"))
        elif type_of(typed[name]) != want:
            findings.append(Finding("error", "key.type", f"{role} key {name!r} must be {want}, got {type_of(typed[name])}"))
        elif type_of(typed[name]) == "S" and typed[name]["S"] == "":
            findings.append(Finding("error", "key.empty", f"{role} key {name!r} cannot be an empty string"))
        else:
            shared = _shared_value(name, existing)
            if shared is not None and typed[name] != shared:
                findings.append(Finding("warn", "key.value",
                                        f"every scanned item has {name!r} = {shared!r}; readers that query that exact "
                                        f"value will never find {typed[name]!r}"))
    for name, counts in samples.items():
        if name in keys:
            continue
        usual, n = counts.most_common(1)[0]
        if name not in typed:
            if n == sum(counts.values()):
                findings.append(Finding("warn", "attr.missing", f"every existing item has {name!r} ({usual})"))
        elif type_of(typed[name]) != usual:
            findings.append(Finding("error", "attr.type",
                                    f"{name!r} is {type_of(typed[name])} but existing items store it as {usual}; "
                                    "code that reads it (e.g. item['score']['S']) will break"))
    for name in typed:
        if name not in keys and samples and name not in samples:
            findings.append(Finding("info", "attr.new", f"{name!r} does not appear in the sampled items"))
    for name, av in typed.items():
        if av == {"S": "null"} and name in keys:
            findings.append(Finding("info", "key.null_string",
                                    f"{name!r} is the string 'null' (a sentinel, not DynamoDB NULL): readers must "
                                    "pass exactly that value"))
    key_of = {k: typed.get(k) for k in keys}
    if all(key_of.values()) and any(all(e.get(k) == v for k, v in key_of.items()) for e in existing):
        findings.append(Finding("warn", "key.exists", "an item with this key is among the scanned items: put-item "
                                "replaces it (keep the attribute_not_exists condition)"))
    return findings


def put_item_command(table_name: str, keys: dict[str, tuple[str, str]]) -> str:
    """put-item that refuses to overwrite; the partition key alone is enough, via a #placeholder."""
    pk = next(name for name, (role, _) in keys.items() if role == "HASH")
    return (f"aws dynamodb put-item --table-name {table_name} --item file://item.json "
            f"--condition-expression \"attribute_not_exists(#pk)\" "
            f"--expression-attribute-names \"#pk={pk}\"")  # map shorthand: survives bash and PowerShell 5.1


def _load(path: str) -> Any:
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        return json.loads(text)
    except (OSError, ValueError, RecursionError) as exc:
        raise InputError(f"cannot read {path}: {exc}") from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("cmd", choices=["check", "build"])
    parser.add_argument("item", help="plain or typed JSON item file")
    parser.add_argument("--table", required=True, help="describe-table JSON")
    parser.add_argument("--items", help="scan JSON with existing Items (samples; strongly recommended)")
    parser.add_argument("--strict", action="store_true", help="treat warnings as errors (exit 1)")
    args = parser.parse_args(argv)
    try:
        table_doc = _load(args.table)
        keys = key_schema(table_doc)
        existing: list = []
        if args.items:
            scan = _load(args.items)
            found = scan.get("Items") if isinstance(scan, dict) else None
            if not isinstance(found, list):
                raise InputError("expected scan JSON with an Items list")
            existing = found
        samples = sample_types(existing)
        typed = build(_load(args.item), keys, samples)
        findings = check(typed, keys, samples, existing)
        if not existing:
            findings.append(Finding("warn", "samples.none", "no --items samples: attribute types and shared key "
                                    "values were NOT checked"))
    except InputError as exc:
        print(f"ERROR input: {exc}", file=sys.stderr)
        return 2
    for f in findings:
        print(f, file=sys.stderr)
    if any(f.level == "error" or (args.strict and f.level == "warn") for f in findings):
        return 1
    if args.cmd == "build":
        print(json.dumps(typed, indent=2))
        name = (table_doc.get("Table", table_doc) or {}).get("TableName") or "<table>"
        print("# " + put_item_command(name, keys), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
