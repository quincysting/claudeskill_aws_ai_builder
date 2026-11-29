"""Build and audit S3 lifecycle configurations for record retention: a landing bucket that expires raw files
after a few days, and an archive bucket that moves curated data to colder classes.

- `rule`: one lifecycle rule in PutBucketLifecycleConfiguration shape (abort-incomplete-multipart included).
- `audit`: findings for {"Rules": [...]} (GetBucketLifecycleConfiguration shape):
  ERROR  transitions out of waterfall order or to an unknown class; leaving a class before its minimum storage
         duration inside one rule; expiration on or before the last transition; an expiration not narrowed by
         a prefix or a tag (whole bucket, or a size filter, which matches under every prefix) shorter than
         --min-retention-days, or Date-based; Expiration Days 0; ExpiredObjectDeleteMarker with Days or Date; a
         rule with no action; duplicate rule IDs; abort-multipart with a tag filter; no rules at all
  WARN   IA before day 30 (billed for 30 days anyway); Disabled rules; early-delete charges; Date-based actions
         (they keep applying after the date); Date and Days mixed in one rule; a prefix- or tag-scoped, or a
         noncurrent, expiration below --min-retention-days; no whole-bucket expiration, or one beyond --max-retention-days;
         whole-bucket expiry on a landing bucket (deletes raw files whether or not the ETL processed them); an
         expiry that pre-empts another rule's transition; no AbortIncompleteMultipartUpload; a versioned bucket
         without noncurrent-version rules; listed objects under 128 KB that won't transition
- `--bucket` mode reads the live lifecycle configuration, versioning and a sample of object sizes.

Lifecycle rules are not a retention control on their own: anyone with s3:PutLifecycleConfiguration can change
them. For records that must not be deleted early, use S3 Object Lock (see security-and-compliance.md).

Python 3.10+, standard library; --bucket needs boto3 and credentials.
Exit codes: 0 no ERROR, 1 ERROR found, 2 bad arguments, malformed input or a failed AWS call.
Test: python -m pytest -q test_lifecycle_audit.py

    python lifecycle_audit.py build --id archive --transition STANDARD_IA:30 --transition GLACIER_IR:365 --expire 2555
    python lifecycle_audit.py audit --config lifecycle.json --min-retention-days 2555 --max-retention-days 3650
    python lifecycle_audit.py audit --config landing.json --landing
    python lifecycle_audit.py audit --bucket example-bucket [--landing]
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Iterable

# S3 lifecycle waterfall: a rule may only move objects to a class further right.
WATERFALL = ["STANDARD", "STANDARD_IA", "INTELLIGENT_TIERING", "ONEZONE_IA", "GLACIER_IR", "GLACIER", "DEEP_ARCHIVE"]
NOT_ALLOWED = {("ONEZONE_IA", "GLACIER_IR")}  # the waterfall's one exception
IA_CLASSES = {"STANDARD_IA", "ONEZONE_IA"}
MIN_DURATION = {"STANDARD_IA": 30, "ONEZONE_IA": 30, "INTELLIGENT_TIERING": 0,
                "GLACIER_IR": 90, "GLACIER": 90, "DEEP_ARCHIVE": 180}
SMALL_OBJECT = 128 * 1024  # objects under this size don't transition by default
ACTIONS = ("Transitions", "Expiration", "NoncurrentVersionTransitions",
           "NoncurrentVersionExpiration", "AbortIncompleteMultipartUpload")

Finding = tuple[str, str]


def rule(rule_id: str, transitions: Iterable[tuple[str, int]] = (), *, expire_days: int | None = None,
         prefix: str = "", abort_mpu_days: int | None = 7) -> dict:
    """One lifecycle rule in PutBucketLifecycleConfiguration shape."""
    r: dict = {"ID": rule_id, "Status": "Enabled", "Filter": {"Prefix": prefix} if prefix else {}}
    t = [{"Days": int(d), "StorageClass": c} for c, d in transitions]
    if t:
        r["Transitions"] = t
    if expire_days is not None:
        r["Expiration"] = {"Days": int(expire_days)}
    if abort_mpu_days is not None:
        r["AbortIncompleteMultipartUpload"] = {"DaysAfterInitiation": int(abort_mpu_days)}
    return r


def _is_days(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _validate(config: object) -> list[dict]:
    """Shape checks. Anything that isn't a parsable lifecycle configuration raises ValueError (exit 2)."""
    if not isinstance(config, dict) or not isinstance(config.get("Rules"), list):
        raise ValueError("config must be a dict with a 'Rules' list (GetBucketLifecycleConfiguration output, or "
                         "the LifecycleConfiguration object)")
    rules = config.get("Rules") or []
    for i, r in enumerate(rules):
        where = f"rule {i}"
        if not isinstance(r, dict):
            raise ValueError(f"{where} is not an object")
        if r.get("Status") not in ("Enabled", "Disabled"):
            raise ValueError(f"{where}: Status must be Enabled or Disabled")
        f = r.get("Filter", {})
        if not isinstance(f, dict) or not isinstance(f.get("And", {}), dict):
            raise ValueError(f"{where}: Filter and Filter.And must be objects")
        a = f.get("And", {})
        if not isinstance(r.get("ID", ""), str):
            raise ValueError(f"{where}: ID must be a string")
        if not all(isinstance(d.get("Prefix", ""), str) for d in (r, f, a)):
            raise ValueError(f"{where}: Prefix must be a string")
        if not isinstance(f.get("Tag", {}), dict) or not isinstance(a.get("Tags", []), list):
            raise ValueError(f"{where}: Filter.Tag must be an object and Filter.And.Tags a list")
        for key, day_key in (("Transitions", "Days"), ("NoncurrentVersionTransitions", "NoncurrentDays")):
            items = r.get(key, [])
            if not isinstance(items, list) or not all(isinstance(t, dict) for t in items):
                raise ValueError(f"{where}: {key} must be a list of objects")
            for t in items:
                if day_key in t and not _is_days(t[day_key]):
                    raise ValueError(f"{where}: {key} {day_key} must be a non-negative integer, got {t[day_key]!r}")
        for key, day_key in (("Expiration", "Days"), ("NoncurrentVersionExpiration", "NoncurrentDays"),
                             ("AbortIncompleteMultipartUpload", "DaysAfterInitiation")):
            block = r.get(key, {})
            if not isinstance(block, dict):
                raise ValueError(f"{where}: {key} must be an object")
            if day_key in block and not _is_days(block[day_key]):
                raise ValueError(f"{where}: {key}.{day_key} must be a non-negative integer, got {block[day_key]!r}")
    return rules


def _scope(r: dict) -> tuple[str, bool, bool]:
    """(prefix, has a tag filter, has a size filter) from Filter, Filter.And or the legacy top-level Prefix."""
    f = r.get("Filter") or {}
    a = f.get("And") or {}
    prefix = f.get("Prefix", a.get("Prefix", r.get("Prefix", ""))) or ""
    tagged = bool(f.get("Tag") or a.get("Tags"))
    sized = any(k in d for d in (f, a) for k in ("ObjectSizeGreaterThan", "ObjectSizeLessThan"))
    return prefix, tagged, sized


def _check_transitions(rid: str, trans: list[dict], out: list[Finding], day_key: str = "Days") -> list[dict]:
    """Waterfall and minimum-duration checks. Returns the day-based transitions sorted by day."""
    days_based = []
    for t in trans:
        cls = t.get("StorageClass")
        if cls not in WATERFALL[1:]:
            out.append(("ERROR", f"{rid}: unknown StorageClass {cls!r}"))
        elif day_key in t:
            days_based.append(t)
        elif "Date" in t:
            out.append(("WARN", f"{rid}: Date-based transition to {cls} is not audited"))
        else:
            out.append(("ERROR", f"{rid}: transition to {cls} has neither {day_key} nor Date"))
    if days_based and len(days_based) != len([t for t in trans if t.get("StorageClass") in WATERFALL[1:]]):
        out.append(("WARN", f"{rid}: mixes Date- and Days-based transitions; their order isn't audited"))
    days_based.sort(key=lambda t: t[day_key])
    prev_class, prev_day = "STANDARD", 0
    for t in days_based:
        cls, day = t["StorageClass"], t[day_key]
        if cls in IA_CLASSES and day < 30:
            out.append(("WARN", f"{rid}: {cls} at day {day}; each object is billed for at least 30 days there"))
        if (WATERFALL.index(cls) <= WATERFALL.index(prev_class) or (prev_class, cls) in NOT_ALLOWED
                or (prev_class != "STANDARD" and day <= prev_day)):
            out.append(("ERROR", f"{rid}: {prev_class}@{prev_day} -> {cls}@{day} breaks the waterfall order"))
        elif prev_class != "STANDARD" and day - prev_day < MIN_DURATION[prev_class]:
            out.append(("ERROR", f"{rid}: leaves {prev_class} after {day - prev_day} days; one rule must "
                                 f"wait its {MIN_DURATION[prev_class]}-day minimum duration"))
        prev_class, prev_day = cls, day
    return days_based


def _overlap(a: dict, b: dict) -> bool:
    """Prefix-overlapping rules. Tag or size filters may make them disjoint, so those don't count."""
    (pa, ta, sa), (pb, tb, sb) = _scope(a), _scope(b)
    return not (ta or tb or sa or sb) and (pa.startswith(pb) or pb.startswith(pa))


def _check_rule(r: dict, out: list[Finding], *, min_retention_days: int | None, landing: bool,
                objs: list[tuple[str, int]] | None, small_ok_glacier: bool) -> int | None:
    """Findings for one Enabled rule. Returns its whole-bucket expiration day, if it has one."""
    rid = r.get("ID", "<no id>")
    prefix, tagged, sized = _scope(r)
    trans = _check_transitions(rid, r.get("Transitions") or [], out)
    _check_transitions(rid + " (noncurrent)", r.get("NoncurrentVersionTransitions") or [], out, "NoncurrentDays")
    expiration = r.get("Expiration") or {}
    exp = expiration.get("Days")
    whole = None
    if exp == 0:
        out.append(("ERROR", f"{rid}: Expiration Days must be a non-zero positive integer (S3 rejects 0)"))
    if expiration.get("ExpiredObjectDeleteMarker") is not None and ("Days" in expiration or "Date" in expiration):
        out.append(("ERROR", f"{rid}: ExpiredObjectDeleteMarker can't be combined with Days or Date"))
    # a prefix or a tag narrows what a rule deletes; a size filter alone matches objects under every prefix
    narrowed = bool(prefix or tagged)
    scope = "the whole bucket" if not sized else "every object its size filter matches"
    where = f"objects under {prefix}" if prefix else "objects with its tag"
    if "Date" in expiration:
        out.append(("WARN", f"{rid}: Date-based expiration keeps expiring new objects after the date"))
        if min_retention_days is not None:
            if not narrowed:
                out.append(("ERROR", f"{rid}: a Date-based expiration deletes {scope} from {expiration['Date']} on, "
                                     f"new objects included, so it can't keep the {min_retention_days}-day "
                                     "retention"))
            else:
                out.append(("WARN", f"{rid}: a Date-based expiration deletes {where} from {expiration['Date']} on; "
                                    f"fine only if none of them must be kept for {min_retention_days} days"))
        if not narrowed and not sized:
            whole = 0  # everything expires: nothing outlives a maximum retention
    if min_retention_days is not None and not narrowed:
        nc = (r.get("NoncurrentVersionExpiration") or {}).get("NoncurrentDays")
        if nc is not None and nc < min_retention_days:
            out.append(("WARN", f"{rid}: deletes noncurrent versions {nc} days after they're replaced, so an "
                                f"overwritten or deleted record goes before the {min_retention_days}-day retention"))
    if exp is not None:
        if min_retention_days is not None and exp < min_retention_days:
            if not narrowed:
                out.append(("ERROR", f"{rid}: deletes {scope} at day {exp}, below the {min_retention_days}-day "
                                     "retention"))
            else:
                out.append(("WARN", f"{rid}: deletes {where} at day {exp}, below the {min_retention_days}-day "
                                    "retention; fine only if no records are among them"))
        if trans:
            last = trans[-1]
            if exp <= last["Days"]:
                out.append(("ERROR", f"{rid}: expires at day {exp}, not after its last transition "
                                     f"(day {last['Days']})"))
            elif exp - last["Days"] < MIN_DURATION[last["StorageClass"]]:
                out.append(("WARN", f"{rid}: deletes {exp - last['Days']} days after moving to "
                                    f"{last['StorageClass']}; you pay its {MIN_DURATION[last['StorageClass']]}"
                                    "-day minimum anyway"))
        if not prefix and not tagged and not sized:
            whole = exp
            if landing:
                out.append(("WARN", f"{rid}: whole-bucket expiry after {exp} days deletes raw files whether "
                                    "or not the ETL processed them; expire a processed/ prefix or a tag instead"))
    if "AbortIncompleteMultipartUpload" in r and tagged:
        out.append(("ERROR", f"{rid}: AbortIncompleteMultipartUpload cannot be used with a tag filter"))
    if objs is not None and trans and not sized:
        if small_ok_glacier and all(t["StorageClass"] in ("GLACIER", "DEEP_ARCHIVE") for t in trans):
            return whole
        scoped = [s for k, s in objs if k.startswith(prefix)]
        small = sum(1 for s in scoped if s < SMALL_OBJECT)
        if small:
            out.append(("WARN", f"{rid}: {small} of {len(scoped)} listed objects are under 128 KB and won't "
                                "transition (add an object size filter or compact the files)"))
    return whole


def audit(config: dict, *, min_retention_days: int | None = None, max_retention_days: int | None = None,
          landing: bool = False, versioned: bool = False,
          objects: Iterable[tuple[str, int]] | None = None) -> list[Finding]:
    """Audit {"Rules": [...]}, or put-bucket-lifecycle-configuration input with a LifecycleConfiguration
    object. objects: (key, size) pairs from a listing, for the small-object check."""
    if isinstance(config, dict) and "Rules" not in config and isinstance(config.get("LifecycleConfiguration"), dict):
        config = {**config["LifecycleConfiguration"],
                  "TransitionDefaultMinimumObjectSize": config.get("TransitionDefaultMinimumObjectSize")}
    rules = _validate(config)
    if not rules:
        return [("ERROR", "no lifecycle rules: nothing transitions or expires")]
    small_ok_glacier = config.get("TransitionDefaultMinimumObjectSize") == "varies_by_storage_class"
    objs = list(objects) if objects is not None else None
    out: list[Finding] = []
    ids = [str(r["ID"]) for r in rules if r.get("ID")]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        out.append(("ERROR", f"duplicate rule ID {dup!r}"))
    enabled = [r for r in rules if r["Status"] == "Enabled"]
    whole_bucket_expiry: list[int] = []
    for r in rules:
        if not any(r.get(k) for k in ACTIONS):  # an empty Expiration {} or Transitions [] counts as no action
            out.append(("ERROR", f"{r.get('ID', '<no id>')}: rule has no action (S3 rejects it)"))
        if r["Status"] != "Enabled":
            out.append(("WARN", f"{r.get('ID', '<no id>')}: rule is Disabled, so it does nothing"))
            continue
        whole = _check_rule(r, out, min_retention_days=min_retention_days, landing=landing, objs=objs,
                            small_ok_glacier=small_ok_glacier)
        if whole is not None:
            whole_bucket_expiry.append(whole)
    for a in enabled:
        a_exp = (a.get("Expiration") or {}).get("Days")
        for b in enabled:
            first = sorted(t["Days"] for t in b.get("Transitions") or [] if "Days" in t)[:1]
            if a is not b and a_exp is not None and first and a_exp <= first[0] and _overlap(a, b):
                out.append(("WARN", f"{a.get('ID')}: expires at day {a_exp}, before {b.get('ID')} transitions "
                                    f"at day {first[0]} on overlapping objects"))
    if max_retention_days is not None:
        if not whole_bucket_expiry:
            out.append(("WARN", f"no whole-bucket expiration: data outlives the {max_retention_days}-day maximum"))
        elif min(whole_bucket_expiry) > max_retention_days:
            out.append(("WARN", f"whole-bucket expiration at day {min(whole_bucket_expiry)} is beyond the "
                                f"{max_retention_days}-day maximum retention"))
    if not any("AbortIncompleteMultipartUpload" in r for r in enabled):
        out.append(("WARN", "no AbortIncompleteMultipartUpload: failed uploads keep costing money"))
    if versioned and not any(r.get("NoncurrentVersionExpiration") or r.get("NoncurrentVersionTransitions")
                             for r in enabled):
        out.append(("WARN", "versioned bucket without noncurrent-version rules: expiration only adds a delete "
                            "marker, and old versions are kept forever"))
    return out


def read_bucket(bucket: str, max_objects: int, s3: Any = None) -> tuple[dict, bool, list[tuple[str, int]]]:
    """(lifecycle config, versioned, first max_objects (key, size) pairs) for a live bucket."""
    if s3 is None:
        import boto3

        s3 = boto3.client("s3")
    try:
        cfg = s3.get_bucket_lifecycle_configuration(Bucket=bucket)
    except Exception as exc:  # botocore ClientError carries .response
        if getattr(exc, "response", {}).get("Error", {}).get("Code") != "NoSuchLifecycleConfiguration":
            raise
        cfg = {"Rules": []}
    # Suspended versioning still keeps the old versions, so treat it as versioned.
    versioned = s3.get_bucket_versioning(Bucket=bucket).get("Status") in ("Enabled", "Suspended")
    objs: list[tuple[str, int]] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        objs += [(o["Key"], o["Size"]) for o in page.get("Contents", [])]
        if len(objs) >= max_objects:  # ponytail: first-N sample; use S3 Inventory for a full lake
            break
    return ({"Rules": cfg.get("Rules", []),
             "TransitionDefaultMinimumObjectSize": cfg.get("TransitionDefaultMinimumObjectSize")},
            versioned, objs[:max_objects])


def _transition(text: str) -> tuple[str, int]:
    cls, _, days = text.partition(":")
    if cls not in WATERFALL[1:] or not (days.isascii() and days.isdigit()):
        raise argparse.ArgumentTypeError(f"expected CLASS:DAYS with CLASS in {WATERFALL[1:]}, got {text!r}")
    return cls, int(days)


def _days(text: str) -> int:
    if not (text.isascii() and text.isdigit()):
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {text!r}")
    return int(text)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Build and audit S3 lifecycle configurations.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="print a one-rule lifecycle configuration as JSON")
    b.add_argument("--id", required=True)
    b.add_argument("--transition", action="append", type=_transition, default=[], help="CLASS:DAYS, repeatable")
    b.add_argument("--expire", type=_days)
    b.add_argument("--prefix", default="")
    a = sub.add_parser("audit", help="audit a configuration file or a live bucket")
    src = a.add_mutually_exclusive_group(required=True)
    src.add_argument("--config", help="JSON file with {'Rules': [...]}")
    src.add_argument("--bucket", help="read the live bucket (lifecycle, versioning, object sizes)")
    a.add_argument("--min-retention-days", type=_days)
    a.add_argument("--max-retention-days", type=_days)
    a.add_argument("--landing", action="store_true", help="the bucket is a raw landing zone")
    a.add_argument("--versioned", action="store_true")
    a.add_argument("--max-objects", type=_days, default=100_000, help="cap on objects listed in --bucket mode")
    return ap


def main(argv: list[str] | None = None, s3: Any = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "build":
            cfg = {"Rules": [rule(args.id, args.transition, expire_days=args.expire, prefix=args.prefix)]}
            findings = audit(cfg)
            print(json.dumps(cfg, indent=2))
            for level, msg in findings:
                print(f"{level}: {msg}", file=sys.stderr)
            return 1 if any(level == "ERROR" for level, _ in findings) else 0
        if args.config:
            with open(args.config, encoding="utf-8-sig") as fh:
                cfg, versioned, objs = json.load(fh), args.versioned, None
        else:
            cfg, versioned, objs = read_bucket(args.bucket, args.max_objects, s3)
        findings = audit(cfg, min_retention_days=args.min_retention_days,
                         max_retention_days=args.max_retention_days, landing=args.landing,
                         versioned=versioned or args.versioned, objects=objs)
    except Exception as exc:  # bad JSON or shape, unreadable file, deep nesting, ImportError, AWS errors
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for level, msg in findings or [("OK", "no findings")]:
        print(f"{level}: {msg}")
    return 1 if any(level == "ERROR" for level, _ in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
