#!/usr/bin/env python3
"""Firehose producer and S3 prefix helpers for a JSON to Parquet lake read by Glue and Redshift Spectrum.

- `put_batches`: PutRecordBatch in batches of at most 500 records and 4 MB, resending only the entries that
  came back with an ErrorCode, with full-jitter backoff. A call can return HTTP 200 with FailedPutCount > 0;
  a producer that ignores the response drops those records silently. Every batch is tried; records still
  rejected after max_attempts raise DeliveryError with their input indices. A non-retryable error propagates
  with `delivery_stats` and `undelivered_indices` (every index not confirmed delivered) attached. Delivery is
  at least once, so deduplicate on a record ID downstream.
- `chunk_records`: the batching on its own. `read_jsonl`: records and 1-based line numbers from a JSON-lines file.
- `firehose_prefix`: evaluates Prefix and ErrorOutputPrefix the way Firehose does (UTC by default; with no
  timestamp expression Firehose appends `yyyy/MM/dd/HH/`), checks the documented prefix rules, and predicts
  the partition columns a Glue crawler makes from the folders (`partition_0`... for plain folders, the key
  for `key=value` folders). `!{partitionKeyFromQuery:k}` and `!{partitionKeyFromLambda:k}` take values from
  `keys`; `firehose_transform.py` is the Lambda that emits the second kind.

CLI (findings go to stderr, results to stdout):
  python firehose_ingest.py prefix --prefix trades/ --error-prefix error/ --at 2026-01-31T23:56:18Z
  python firehose_ingest.py prefix --prefix 'orders/year=!{timestamp:yyyy}/month=!{timestamp:MM}/'       --error-prefix 'errors/!{firehose:error-output-type}/' --table-root s3://example-bucket/orders/
  python firehose_ingest.py send --stream example-stream --file records.jsonl --region REGION [--dry-run]
Exit 0 ok (warnings allowed), 1 prefix errors or undelivered records, 2 bad arguments, unreadable input or a
failed AWS call. After 1 or 2 from `send`, stderr carries the counts and the file line numbers that were not
confirmed delivered.

Python 3.10+, standard library; `send` without --dry-run imports boto3.
Test: python -m pytest -q test_firehose_ingest.py
"""

import argparse
import json
import random
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence


class InputError(ValueError):
    """Bad user input (exit code 2)."""


class DeliveryError(RuntimeError):
    """Records still rejected by Firehose after the last attempt (all batches were tried).
    `failed_indices` are positions in the input, so exactly those records can be resent."""

    def __init__(self, failed_indices: list[int], codes: dict[str, int], stats: dict[str, int]) -> None:
        super().__init__(f"{len(failed_indices)} of {stats['records']} record(s) not delivered after retries "
                         f"(first index {failed_indices[0]}): {codes}")
        self.failed_indices = failed_indices
        self.codes = codes
        self.stats = stats

    @property
    def failed(self) -> int:
        return len(self.failed_indices)


@dataclass(frozen=True)
class Finding:
    level: str  # error | warn | info
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.level.upper()} {self.code}: {self.message}"


def _has_error(findings: Sequence[Finding]) -> bool:
    return any(f.level == "error" for f in findings)


# ----------------------------------------------------------------------- prefix

_EXPR = re.compile(r"!\{([A-Za-z]+):([^}]*)\}")
_TS = {"yyyy": "%Y", "yy": "%y", "MM": "%m", "dd": "%d", "HH": "%H", "mm": "%M", "ss": "%S"}
_RANDOM = "RANDOMSTRNG"  # stands in for the 11-character !{firehose:random-string}
MAX_PREFIX = 512


def _format_timestamp(pattern: str, when: datetime) -> str:
    """Subset of Java DateTimeFormatter that Firehose prefixes use; 'text' is literal."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if c == "'":
            j = pattern.find("'", i + 1)
            if j < 0:
                raise InputError(f"unterminated quote in timestamp pattern {pattern!r}")
            out.append(pattern[i + 1:j] or "'")
            i = j + 1
        elif c.isalpha():
            j = i
            while j < len(pattern) and pattern[j] == c:
                j += 1
            token = pattern[i:j]
            if token == "DDD":
                out.append(f"{when.timetuple().tm_yday:03d}")
            elif token in _TS:
                out.append(when.strftime(_TS[token]))
            else:
                raise InputError(f"timestamp token {token!r} not supported (yyyy yy MM dd DDD HH mm ss)")
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _evaluate(template: str, when: datetime, keys: dict[str, str], error_type: str) -> str:
    if "!{" in _EXPR.sub("", template):
        raise InputError(f"'!{{' may only start a !{{namespace:value}} expression: {template!r}")

    def one(m: re.Match[str]) -> str:
        ns, value = m.group(1), m.group(2)
        if ns == "timestamp":
            return _format_timestamp(value, when)
        if ns == "firehose" and value == "random-string":
            return _RANDOM
        if ns == "firehose" and value == "error-output-type":
            return error_type
        if ns in ("partitionKeyFromQuery", "partitionKeyFromLambda"):
            return keys.get(value, f"<{value}>")
        raise InputError(f"unknown expression !{{{ns}:{value}}}")

    return _EXPR.sub(one, template)


def _partitions(evaluated: str, root: str) -> tuple[list[str], list[str]]:
    rel = evaluated[len(root):] if evaluated.startswith(root) else evaluated
    folders = [s for s in rel[: rel.rfind("/") + 1].split("/") if s]  # text after the last / is a file-name prefix
    names = [s.split("=", 1)[0].lower() if "=" in s else f"partition_{i}" for i, s in enumerate(folders)]
    values = [s.split("=", 1)[1] if "=" in s else s for s in folders]
    return names, values


def firehose_prefix(
    prefix: str,
    error_prefix: str | None = None,
    when: datetime | None = None,
    *,
    table_root: str | None = None,
    keys: dict[str, str] | None = None,
    error_type: str = "processing-failed",
) -> tuple[dict, list[Finding]]:
    """Evaluate Prefix/ErrorOutputPrefix in UTC and predict crawler partition columns.
    A naive `when` is taken as UTC (Firehose's default prefix time zone)."""
    when = when or datetime.now(timezone.utc)
    when = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)
    keys = keys or {}
    findings: list[Finding] = []
    exprs = [(m.group(1), m.group(2)) for m in _EXPR.finditer(prefix)]
    error_exprs = [(m.group(1), m.group(2)) for m in _EXPR.finditer(error_prefix or "")]
    error_type_expr = ("firehose", "error-output-type")
    if error_type_expr in exprs:
        findings.append(Finding("error", "prefix.error_type_in_prefix",
                                "Prefix can't contain !{firehose:error-output-type}"))
    if exprs and not error_prefix:
        findings.append(Finding("error", "prefix.error_prefix_required",
                                "ErrorOutputPrefix can be null only if Prefix has no expressions"))
    elif exprs and not error_exprs:
        findings.append(Finding("warn", "prefix.error_type_console",
                                "the console requires an ErrorOutputPrefix with !{firehose:error-output-type} when "
                                "the Prefix has expressions (the API accepts a static one)"))
    elif error_exprs and error_type_expr not in error_exprs:
        findings.append(Finding("error", "prefix.error_type_missing",
                                "an ErrorOutputPrefix with expressions must include !{firehose:error-output-type}"))
    if any(ns.startswith("partitionKey") for ns, _ in error_exprs):
        findings.append(Finding("error", "prefix.partition_key_in_error_prefix",
                                "partitionKeyFromQuery/Lambda can't be used in ErrorOutputPrefix"))
    effective = prefix
    dynamic = any(ns.startswith("partitionKey") for ns, _ in exprs)
    if dynamic and not any(ns == "timestamp" for ns, _ in exprs):
        findings.append(Finding("info", "prefix.dynamic_no_time_path",
                                "dynamic partitioning prefix: evaluated without an appended time path (as in the "
                                "AWS dynamic-partitioning example); verify against the bucket"))
    elif not any(ns == "timestamp" for ns, _ in exprs):
        effective = prefix + "!{timestamp:yyyy/MM/dd/HH/}"
        findings.append(Finding("info", "prefix.default_time_path",
                                "no timestamp expression, so Firehose appends yyyy/MM/dd/HH/ (UTC by default)"))
        if prefix and not prefix.endswith("/"):
            findings.append(Finding("warn", "prefix.no_trailing_slash",
                                    f"the time path is glued on: {prefix}yyyy/... (add a trailing '/')"))
    success = _evaluate(effective, when, keys, error_type)
    if success and not success.endswith("/"):
        findings.append(Finding("warn", "prefix.no_trailing_slash",
                                f"{success!r} doesn't end in '/': its last part becomes part of the object name"))
    error = _evaluate(error_prefix or "", when, keys, error_type) if error_exprs else None
    for label, value in (("Prefix", success), ("ErrorOutputPrefix", error if error_exprs else error_prefix)):
        if value is not None and len(value) > MAX_PREFIX:
            findings.append(Finding("error", "prefix.too_long", f"{label} is {len(value)} > {MAX_PREFIX} characters"))
    if error_prefix and not error_exprs:
        findings.append(Finding("info", "prefix.error_prefix_static",
                                "ErrorOutputPrefix has no expressions; Firehose adds folders under it at runtime "
                                "(layout not documented, check the bucket)"))
    if not error_prefix and not exprs:
        findings.append(Finding("warn", "prefix.no_error_prefix",
                                "no ErrorOutputPrefix: failed records are written under the Prefix itself "
                                "(<prefix><error-output-type>/...), i.e. inside the table location"))
    if table_root is not None:
        if table_root.startswith("s3://"):  # the form svv_external_tables / Glue show: drop s3://bucket/
            table_root = table_root[5:].partition("/")[2]
        root = table_root if table_root.endswith("/") or not table_root else table_root + "/"
        if not success.startswith(root):
            findings.append(Finding("warn", "prefix.table_root_mismatch",
                                    f"table root {root!r} is not a prefix of {success!r}; partitions counted from "
                                    "the bucket root"))
    else:  # static text before the first expression, cut back to a folder boundary
        static = prefix.split("!{", 1)[0]
        root = static[: static.rfind("/") + 1]
    names, values = _partitions(success, root)
    if any(n.startswith("partition_") for n in names):
        findings.append(Finding("warn", "prefix.non_hive_partitions",
                                f"the crawler will name these folders {', '.join(names)}; use key=value folders "
                                "such as year=!{timestamp:yyyy}/month=!{timestamp:MM}/ for readable columns"))
    if _RANDOM in "/".join(values):
        findings.append(Finding("warn", "prefix.random_partition",
                                "random-string inside a folder makes one partition per object"))
    if names:
        findings.append(Finding("warn", "prefix.register_partitions",
                                "if the Glue table is partitioned (a crawler on these folders makes it so), each new "
                                "folder is invisible to Spectrum until a crawl or ALTER TABLE ADD PARTITION registers "
                                "it, so count(*) can be 0 after the first crawl; an unpartitioned table reads all "
                                "subfolders at once but can't prune"))
    return {"prefix": success, "error_prefix": error, "table_root": root,
            "partition_columns": names, "partition_values": values}, findings


# ------------------------------------------------------------------------- send

MAX_BATCH_RECORDS = 500
# The API page says "1,000 KB" / "4 MB", the quota page "1,000 KiB" / "4 MiB": use the smaller readings.
MAX_RECORD_BYTES = 1_000_000  # per record, before base64
MAX_BATCH_BYTES = 4_000_000  # per PutRecordBatch request
RETRYABLE = frozenset({"ServiceUnavailableException", "InternalFailure", "ThrottlingException"})
_STREAM = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")


def chunk_records(payloads: Iterable[bytes]) -> list[list[bytes]]:
    """Split records into PutRecordBatch-sized batches (<= 500 records, <= 4 MB)."""
    batches: list[list[bytes]] = []
    current: list[bytes] = []
    size = 0
    for n, data in enumerate(payloads, 1):
        if not isinstance(data, (bytes, bytearray)):
            raise InputError(f"record {n} must be bytes")
        if not 0 < len(data) <= MAX_RECORD_BYTES:
            raise InputError(f"record {n} is {len(data)} bytes (allowed 1..{MAX_RECORD_BYTES})")
        if current and (len(current) == MAX_BATCH_RECORDS or size + len(data) > MAX_BATCH_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(bytes(data))
        size += len(data)
    if current:
        batches.append(current)
    return batches


def _error_code(exc: BaseException) -> str | None:
    response = getattr(exc, "response", None)
    return response.get("Error", {}).get("Code") if isinstance(response, dict) else None


def _with_progress(exc: BaseException, stats: dict[str, int], undelivered: list[int], pending: list,
                   offset: int) -> BaseException:
    """Attach the partial counts and every index not confirmed delivered (earlier rejects, this batch, and the
    batches never sent), so a caller resends exactly those records."""
    try:
        exc.delivery_stats = dict(stats)  # type: ignore[attr-defined]
        exc.undelivered_indices = undelivered + [i for i, _ in pending] + list(range(offset, stats["records"]))
    except AttributeError:   # exception types with __slots__ can't carry the attributes
        pass
    return exc


def put_batches(
    client,
    stream: str,
    payloads: Iterable[bytes],
    *,
    max_attempts: int = 5,
    base_delay: float = 0.2,
    max_delay: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[], float] = random.random,
) -> dict[str, int]:
    """Send records and resend only rejected ones, with full-jitter backoff.
    Every batch is tried; if any record is still rejected after max_attempts, DeliveryError lists
    the input indices to resend. Any other error (non-retryable AWS error, credentials, network)
    propagates with `exc.delivery_stats` (partial counts) and `exc.undelivered_indices` (every
    input index not confirmed delivered, including the batches never sent) attached.
    Delivery is at-least-once: a timed-out call may have landed, so dedupe downstream."""
    if not _STREAM.match(stream):
        raise InputError(f"invalid Firehose stream name {stream!r}")
    if max_attempts < 1:
        raise InputError("max_attempts must be >= 1")
    batches = chunk_records(payloads)
    stats = {"records": sum(map(len, batches)), "batches": len(batches), "calls": 0, "resent": 0,
             "delivered": 0}
    undelivered: list[int] = []
    codes: Counter[str] = Counter()
    offset = 0
    for batch in batches:
        pending = list(enumerate(batch, offset))
        offset += len(batch)
        last_codes: dict[str, int] = {}
        for attempt in range(max_attempts):
            if attempt:
                sleep(rand() * min(max_delay, base_delay * 2 ** attempt))
                stats["resent"] += len(pending)
            stats["calls"] += 1
            try:
                response = client.put_record_batch(
                    DeliveryStreamName=stream, Records=[{"Data": d} for _, d in pending])
            except Exception as exc:  # botocore ClientError carries .response
                code = _error_code(exc)
                if code not in RETRYABLE:
                    raise _with_progress(exc, stats, undelivered, pending, offset)
                last_codes = {code: len(pending)}
                continue
            entries = response.get("RequestResponses") or []
            if len(entries) != len(pending):   # this batch's outcome is unknown; earlier batches' results stand
                raise _with_progress(RuntimeError(f"RequestResponses has {len(entries)} entries for {len(pending)} "
                                                  "records"), stats, undelivered, pending, offset)
            failed = [(p, e) for p, e in zip(pending, entries) if e.get("ErrorCode") or not e.get("RecordId")]
            stats["delivered"] += len(pending) - len(failed)
            pending = [p for p, _ in failed]
            last_codes = dict(Counter(e.get("ErrorCode", "NoRecordId") for _, e in failed))
            if not pending:
                break
        undelivered += [i for i, _ in pending]
        if pending:
            codes.update(last_codes)
    if undelivered:
        raise DeliveryError(undelivered, dict(codes), stats)
    return stats


def read_jsonl(path: str, newline: bool) -> tuple[list[bytes], list[int]]:
    """Records from a JSON-lines file (blank lines skipped) and their 1-based line numbers."""
    records, lines = [], []
    with open(path, encoding="utf-8-sig") as fh:  # tolerate a BOM (PowerShell 5.1 Out-File)
        for n, line in enumerate(fh, 1):
            text = line.strip()
            if not text:
                continue
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                raise InputError(f"{path}:{n} is not JSON ({exc.msg})") from None
            records.append((text + "\n" if newline else text).encode("utf-8"))
            lines.append(n)
    return records, lines


# -------------------------------------------------------------------------- cli

def _parse_when(text: str | None) -> datetime | None:
    if text is None:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise InputError(f"--at {text!r} is not an ISO-8601 time") from None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _keys(pairs: Sequence[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            raise InputError(f"--key {pair!r} must be name=value")
        out[name] = value
    return out


def _send(args: argparse.Namespace, client=None) -> tuple[int, str]:
    records, line_nos = read_jsonl(args.file, args.newline)
    if args.dry_run:
        return 0, json.dumps({"records": len(records), "batches": len(chunk_records(records))})
    try:
        if client is None:
            import boto3
            client = boto3.client("firehose", region_name=args.region)
        return 0, json.dumps(put_batches(client, args.stream, records))
    except InputError:
        raise
    except DeliveryError as exc:
        print(f"ERROR delivery: {exc}", file=sys.stderr)
        print(json.dumps({**exc.stats, "undelivered_lines": [line_nos[i] for i in exc.failed_indices]}),
              file=sys.stderr)
        return 1, ""
    except Exception as exc:  # no boto3, credentials, network, non-retryable AWS errors
        print(f"ERROR aws: {type(exc).__name__}: {exc}", file=sys.stderr)
        left = getattr(exc, "undelivered_indices", range(len(records)))
        print(json.dumps({**getattr(exc, "delivery_stats", {}),
                          "undelivered_lines": [line_nos[i] for i in left]}), file=sys.stderr)
        return 2, ""


def main(argv: Sequence[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description="Firehose producer and S3 prefix helpers.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    px = sub.add_parser("prefix", help="evaluate a Firehose S3 prefix")
    px.add_argument("--prefix", required=True)
    px.add_argument("--error-prefix")
    px.add_argument("--at", help="ISO-8601 time, default now (UTC)")
    px.add_argument("--table-root", help="Glue table location below the bucket, e.g. orders/ or s3://bucket/orders/")
    px.add_argument("--key", action="append", default=[], help="partition key value, name=value")
    sd = sub.add_parser("send", help="PutRecordBatch a JSON-lines file with retries")
    sd.add_argument("--stream", required=True)
    sd.add_argument("--file", required=True)
    sd.add_argument("--newline", action="store_true", help="append \n to each record")
    sd.add_argument("--region")
    sd.add_argument("--dry-run", action="store_true", help="only validate and batch")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "prefix":
            result, findings = firehose_prefix(args.prefix, args.error_prefix, _parse_when(args.at),
                                               table_root=args.table_root, keys=_keys(args.key))
            output = json.dumps(result, indent=2)
        else:
            code, output = _send(args, client)
            if code:
                return code
            findings = []
    except (ValueError, OSError) as exc:  # InputError, undecodable or unreadable file
        print(f"ERROR input: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding, file=sys.stderr)
    if _has_error(findings):
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
