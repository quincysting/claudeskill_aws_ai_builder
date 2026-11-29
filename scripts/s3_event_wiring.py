"""Check, trace and safely add S3 event notifications to Lambda.

Three things go wrong when an S3 event pipeline is wired by script:

1. S3 rejects two rules (Lambda, SQS or SNS, in any mix) whose event types, prefixes and suffixes all overlap.
   `conflicts()` finds them before you call AWS.
2. PutBucketNotificationConfiguration replaces the whole configuration. The console merges for you, the API
   doesn't. `merge_rule()` adds or replaces one Lambda rule by Id and keeps everything else, including the
   queue, topic and EventBridge settings. S3 also needs permission to invoke the function, which the console
   adds and the API doesn't (`allow_s3_invoke`).
3. A function that writes into a bucket can trigger itself again, directly or through other functions.
   `trace()` follows a new object through the rules and flags the loop.

- `rules_from_config(cfg)` / `rule_to_config(rule)`: get_bucket_notification_configuration <-> `Rule`.
- `overlaps(a, b)` / `conflicts(rules)`: pairs S3 would reject as ambiguous.
- `notes(rules)`: rules that only fire on `s3:ObjectCreated:Put` (they miss multipart uploads and copies) and
  rules with no prefix (they fire on every matching key in the bucket, other jobs' output included).
- `merge_rule(cfg, rule)`: the new full configuration; ValueError on an overlap or an Id used by a queue or topic.
- `allow_s3_invoke(lam, function_arn, bucket)`: the Lambda resource-policy statement, with SourceAccount.
- `trace(rules, writes, bucket, key)` / `load_spec(path)`: offline walk through a pipeline spec
  (see fixtures/s3_event_wiring/pipeline_spec.json).

CLI (`--region` goes after the subcommand):
    python s3_event_wiring.py show  --bucket example-bucket
    python s3_event_wiring.py add   --bucket example-bucket --id start_crawler \\
        --function-arn arn:aws:lambda:us-east-1:111122223333:function:crawl \\
        --prefix analysis/ --suffix .json --events 's3:ObjectCreated:*'        # dry run; --yes writes it
    python s3_event_wiring.py trace --spec fixtures/s3_event_wiring/pipeline_spec.json \\
        --bucket example-audio-in --key call.mp3

Exit codes: show 0 clean, 1 overlapping rules; add 0 printed or written, 1 refused (overlap or Id clash);
trace 0 no loop, 1 loop. 2 for bad arguments, an unreadable spec or a failed AWS call.
Python 3.10+, standard library; boto3 only for `show` and `add`. Test: python -m pytest -q test_s3_event_wiring.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from typing import Any, NamedTuple

DEFAULT_EVENTS = ("s3:ObjectCreated:*",)
_DESTINATIONS = (
    ("LambdaFunctionConfigurations", "LambdaFunctionArn"),
    ("QueueConfigurations", "QueueArn"),
    ("TopicConfigurations", "TopicArn"),
)


class Rule(NamedTuple):
    id: str
    target: str  # function/queue/topic ARN, or a plain name in an offline spec
    events: tuple[str, ...] = DEFAULT_EVENTS
    prefix: str = ""
    suffix: str = ""


def _filter_value(cfg: dict[str, Any], name: str) -> str:
    # S3 returns "Prefix"/"Suffix" and accepts "prefix"/"suffix".
    for rule in (cfg.get("Filter") or {}).get("Key", {}).get("FilterRules", []):
        if str(rule.get("Name", "")).lower() == name:
            return str(rule.get("Value", ""))
    return ""


def rules_from_config(config: dict[str, Any]) -> list[Rule]:
    """All rules in a get_bucket_notification_configuration response."""
    return [
        Rule(c.get("Id", ""), c[arn_field], tuple(c["Events"]), _filter_value(c, "prefix"), _filter_value(c, "suffix"))
        for list_name, arn_field in _DESTINATIONS
        for c in config.get(list_name) or []
    ]


def rule_to_config(rule: Rule) -> dict[str, Any]:
    """A LambdaFunctionConfigurations entry."""
    cfg: dict[str, Any] = {"Id": rule.id, "LambdaFunctionArn": rule.target, "Events": list(rule.events)}
    filters = [{"Name": n, "Value": v} for n, v in (("prefix", rule.prefix), ("suffix", rule.suffix)) if v]
    if filters:
        cfg["Filter"] = {"Key": {"FilterRules": filters}}
    return cfg


def _event_matches(pattern: str, event: str) -> bool:
    """'s3:ObjectCreated:*' matches 's3:ObjectCreated:Put'."""
    return event == pattern or (pattern.endswith("*") and event.startswith(pattern[:-1]))


def overlaps(a: Rule, b: Rule) -> bool:
    """True when S3 would reject the pair as ambiguous: events, prefixes and suffixes all overlap."""
    events = any(_event_matches(x, y) or _event_matches(y, x) for x in a.events for y in b.events)
    prefixes = a.prefix.startswith(b.prefix) or b.prefix.startswith(a.prefix)
    suffixes = a.suffix.endswith(b.suffix) or b.suffix.endswith(a.suffix)
    return events and prefixes and suffixes


def conflicts(rules: list[Rule]) -> list[tuple[Rule, Rule]]:
    return [(a, b) for i, a in enumerate(rules) for b in rules[i + 1:] if overlaps(a, b)]


def notes(rules: list[Rule]) -> list[str]:
    """Rules that are valid but often not what was meant."""
    out = []
    for r in rules:
        created = [e for e in r.events if e.startswith("s3:ObjectCreated:")]
        if created and all(e == "s3:ObjectCreated:Put" for e in created):
            out.append(f"{r.id}: s3:ObjectCreated:Put only, so multipart uploads (CompleteMultipartUpload) and "
                       "copies don't fire it; use s3:ObjectCreated:* unless that is intended")
        if not r.prefix:
            out.append(f"{r.id}: no prefix filter, so any matching key in the bucket fires it")
    return out


def merge_rule(config: dict[str, Any], rule: Rule) -> dict[str, Any]:
    """New full configuration with `rule` added (or replaced by Id). Raises ValueError on overlap."""
    base = {k: v for k, v in config.items() if k != "ResponseMetadata"}
    other_ids = {c.get("Id") for name, _ in _DESTINATIONS[1:] for c in base.get(name) or []}
    if rule.id in other_ids:  # Ids must be unique across Lambda, SQS and SNS rules
        raise ValueError(f"Id {rule.id!r} is already used by a queue or topic rule")
    kept = [c for c in base.get("LambdaFunctionConfigurations") or [] if c.get("Id") != rule.id]
    merged = {**base, "LambdaFunctionConfigurations": [*kept, rule_to_config(rule)]}
    clashes = conflicts(rules_from_config(merged))
    if clashes:
        pairs = ", ".join(f"{a.id} <> {b.id}" for a, b in clashes)
        raise ValueError(f"overlapping notification rules: {pairs}")
    return merged


def allow_s3_invoke(lam: Any, function_arn: str, bucket: str, bucket_account: str = "") -> bool:
    """Let S3 invoke the function for this bucket. Returns False if the statement already exists.

    `bucket_account` defaults to the function's account; pass the owner's account for a cross-account bucket.
    SourceAccount stops a bucket with the same name in another account from invoking the function.
    """
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", bucket)
    try:
        lam.add_permission(
            FunctionName=function_arn,
            StatementId=f"s3-{safe}-{hashlib.sha256(bucket.encode()).hexdigest()[:8]}"[:100],  # a.b and a-b differ
            Action="lambda:InvokeFunction",
            Principal="s3.amazonaws.com",
            SourceArn=f"arn:aws:s3:::{bucket}",
            SourceAccount=bucket_account or function_arn.split(":")[4],
        )
        return True
    except lam.exceptions.ResourceConflictException:
        return False


def matches(rule: Rule, key: str, event: str = "s3:ObjectCreated:Put") -> bool:
    return key.startswith(rule.prefix) and key.endswith(rule.suffix) and any(_event_matches(p, event) for p in rule.events)


def trace(
    rules: dict[str, list[Rule]],
    writes: dict[str, list[tuple[str, str]]],
    bucket: str,
    key: str,
    event: str = "s3:ObjectCreated:Put",
) -> tuple[list[str], bool]:
    """Follow a new object through the rules. `writes` maps a target to the (bucket, key) objects it creates.

    Returns (indented steps, looped). A target that fires again in its own chain is a loop. Every object in the
    chain is assumed to arrive as `event` (e.g. s3:ObjectCreated:CompleteMultipartUpload for big files).
    """
    steps: list[str] = []
    looped = False

    def walk(b: str, k: str, chain: frozenset[str], depth: int) -> None:
        nonlocal looped
        for rule in rules.get(b, []):
            if not matches(rule, k, event):
                continue
            steps.append(f"{'  ' * depth}{b}/{k} -> [{rule.id}] -> {rule.target}")
            if rule.target in chain:
                looped = True
                steps.append(f"{'  ' * (depth + 1)}LOOP: {rule.target} already ran in this chain")
                continue
            for out_bucket, out_key in writes.get(rule.target, []):
                walk(out_bucket, out_key, chain | {rule.target}, depth + 1)

    walk(bucket, key, frozenset(), 0)
    return steps, looped


def load_spec(path: str) -> tuple[dict[str, list[Rule]], dict[str, list[tuple[str, str]]]]:
    """Offline spec: {"rules": {bucket: [{id, target, events?, prefix?, suffix?}]}, "writes": {target: [[bucket, key]]}}."""
    with open(path, encoding="utf-8-sig") as f:  # -sig: PowerShell redirection can add a BOM
        spec = json.load(f)
    if not isinstance(spec, dict) or not isinstance(spec.get("rules"), dict):
        raise ValueError("spec needs a 'rules' object keyed by bucket")

    def strings(value: Any, what: str) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{what} must be a list of strings, got {value!r}")
        return value

    rules: dict[str, list[Rule]] = {}
    for bucket, bucket_rules in spec["rules"].items():
        if not isinstance(bucket_rules, list) or not all(isinstance(r, dict) for r in bucket_rules):
            raise ValueError(f"rules[{bucket!r}] must be a list of rule objects")
        for r in bucket_rules:
            if not all(isinstance(r.get(k, ""), str) for k in ("id", "target", "prefix", "suffix"))                     or not r.get("id") or not r.get("target"):
                raise ValueError(f"rule in {bucket!r} needs string id and target (prefix and suffix strings): {r!r}")
        rules[bucket] = [Rule(r["id"], r["target"], tuple(strings(r.get("events", list(DEFAULT_EVENTS)), "events")),
                              r.get("prefix", ""), r.get("suffix", "")) for r in bucket_rules]
    writes: dict[str, list[tuple[str, str]]] = {}
    if not isinstance(spec.get("writes") or {}, dict):
        raise ValueError("'writes' must be an object keyed by target")
    for target, outs in (spec.get("writes") or {}).items():
        if not isinstance(outs, list) or not all(isinstance(o, list) and len(o) == 2 for o in outs):
            raise ValueError(f"writes[{target!r}] must be a list of [bucket, key] pairs, got {outs!r}")
        writes[target] = [(str(o[0]), str(o[1])) for o in outs]
    return rules, writes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check, trace and safely add S3 -> Lambda notifications.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    show = sub.add_parser("show", help="list a bucket's rules, overlaps and notes")
    show.add_argument("--bucket", required=True)
    show.add_argument("--region")
    add = sub.add_parser("add", help="merge one Lambda rule into a bucket (dry run unless --yes)")
    add.add_argument("--bucket", required=True)
    add.add_argument("--id", required=True)
    add.add_argument("--function-arn", required=True)
    add.add_argument("--prefix", default="")
    add.add_argument("--suffix", default="")
    add.add_argument("--events", nargs="+", default=list(DEFAULT_EVENTS))
    add.add_argument("--bucket-account", default="", help="bucket owner, if not the function's account")
    add.add_argument("--region")
    add.add_argument("--yes", action="store_true", help="grant invoke permission and write the configuration")
    tr = sub.add_parser("trace", help="follow a new object through an offline spec")
    tr.add_argument("--spec", required=True)
    tr.add_argument("--bucket", required=True)
    tr.add_argument("--key", required=True)
    tr.add_argument("--event", default="s3:ObjectCreated:Put")
    return parser


def _live(args: argparse.Namespace, s3: Any, lam: Any) -> int:
    if s3 is None:
        import boto3  # only the live commands need AWS

        s3 = boto3.client("s3", region_name=args.region)
    config = s3.get_bucket_notification_configuration(Bucket=args.bucket)
    if args.cmd == "show":
        rules = rules_from_config(config)
        for r in rules:
            print(f"{r.id}: {','.join(r.events)} prefix={r.prefix!r} suffix={r.suffix!r} -> {r.target}")
        for line in notes(rules):
            print(f"NOTE {line}")
        clashes = conflicts(rules)
        for a, b in clashes:
            print(f"OVERLAP {a.id} <> {b.id}")
        return 1 if clashes else 0

    rule = Rule(args.id, args.function_arn, tuple(args.events), args.prefix, args.suffix)
    try:
        merged = merge_rule(config, rule)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(merged, indent=2))
    for line in notes([rule]):
        print(f"NOTE {line}", file=sys.stderr)
    if not args.yes:
        print("dry run: add --yes to grant invoke permission and write this configuration", file=sys.stderr)
        return 0
    if lam is None:
        import boto3

        lam = boto3.client("lambda", region_name=args.region)
    allow_s3_invoke(lam, args.function_arn, args.bucket, args.bucket_account)  # before the put: S3 checks it
    s3.put_bucket_notification_configuration(Bucket=args.bucket, NotificationConfiguration=merged)
    print(f"written: {len(merged['LambdaFunctionConfigurations'])} Lambda rule(s) on {args.bucket}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None, s3: Any = None, lam: Any = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "trace":
            steps, looped = trace(*load_spec(args.spec), args.bucket, args.key, args.event)
            print("\n".join(steps) or "no rule matches this object")
            return 1 if looped else 0
        return _live(args, s3, lam)
    except Exception as exc:  # OSError, bad JSON or spec, ClientError, NoCredentialsError, ...
        print(f"{args.cmd} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
