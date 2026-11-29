#!/usr/bin/env python3
"""S3 -> SQS -> Lambda -> Textract AnalyzeDocument (FORMS) -> DynamoDB consumer for application forms
(loan, KYC) that survives S3's test message, writes once per object version however often a message is
retried, and keeps every ticked box.

Functions: `lambda_handler` (the SQS consumer), `s3_objects` (SQS message -> created S3 objects),
`record_id`, `extract_pairs` (Textract blocks -> key/value pairs), `build_record` and `validate`
(pairs -> record + issue codes), `put_once` (conditional put), `main` (CLI). Adapt `FIELDS`, `REQUIRED`
and `DOB_FORMATS` to your form.

* ``s3:TestEvent`` (sent when the notification is created) is acked, not crashed on. A consumer that reads
  ``body['Records']`` raises ``KeyError``, and with no DLQ the message comes back every visibility timeout
  until the retention period ends. Folder placeholders (keys ending in ``/``) are skipped.
* S3 event keys are URL-decoded (``unquote_plus``) before calling Textract.
* Failed messages are reported, never swallowed:
  - with ``PARTIAL_BATCH_RESPONSE=true`` (set only when the event source mapping has
    ``FunctionResponseTypes=["ReportBatchItemFailures"]``) just the failed messages are returned for retry;
  - otherwise the invocation raises, so the whole batch is retried. Idempotent writes make that safe.
  The queue needs a redrive policy (DLQ + maxReceiveCount).
* Idempotent writes:
  - id = uuid5(s3 uri + versionId + eTag); the eTag matters when versioning is suspended (versionId "null");
  - a strongly consistent Query on the id first, so a redelivery or a re-upload of the same version skips the
    paid Textract call;
  - then a conditional put ``attribute_not_exists(id)``.
  Raise mode re-runs good messages next to a poison one (harmless thanks to idempotency, but they share its fate
  at maxReceiveCount), so prefer ``PARTIAL_BATCH_RESPONSE=true``.
  The table may be PK ``id`` only, or PK ``id`` + a sort key named in ``SORT_KEY`` (e.g. ``date_time``);
  the SK then gets the object's versionId and ETag, which are the same on every delivery of that version.
* Documents Textract can never read (unsupported, bad, too large) get a ``needs_review`` stub item and are acked,
  not retried into the DLQ.
* No ``trp`` layer: the raw Textract blocks are parsed here.
  - Label matching is tolerant ("E-mail:" == "Email").
  - All ticked boxes are kept.
  - Multi-page forms merge into one item; differing values for a field raise ``conflict:<field>``.
* Validation (required fields, e-mail, phone, date of birth, low word-level OCR confidence) sets
  ``needs_review`` so your own review queue picks the item up (Amazon A2I, which Textract's HumanLoopConfig
  uses, takes no new customers since July 2026). Field values are never logged.

Lambda env: TABLE_NAME, MIN_CONFIDENCE (default 80), SORT_KEY (optional), PARTIAL_BATCH_RESPONSE (true only
when the event source mapping has ReportBatchItemFailures). The queue needs a redrive policy and a visibility
timeout of at least six times the function timeout.
IAM: s3:GetObject on the form prefix, textract:AnalyzeDocument, dynamodb:Query + PutItem on the table.
Sync AnalyzeDocument takes JPEG, PNG and single-page PDF or TIFF up to 10 MB; multipage PDFs need
StartDocumentAnalysis, and land here as an ``unprocessable:`` stub.

CLI (values masked unless --show-values; --save-response writes the raw OCR text, mode 0600 on POSIX):
    python textract_form_consumer.py extract textract_response.json
    python textract_form_consumer.py --region us-east-1 analyze --s3 s3://example-bucket/forms/a.jpg
    python textract_form_consumer.py analyze --file form.jpg --save-response out.json

Exit codes: 0 clean, 1 needs review, 2 bad input or AWS error. Python 3.10+, standard library; the Lambda
handler and `analyze` need boto3. Test: python -m pytest -q scripts/test_textract_form_consumer.py
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import uuid
from datetime import date, datetime, timezone
from functools import cache
from pathlib import Path
from urllib.parse import unquote_plus

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)

# canonical field -> normalised label aliases (see norm_label)
FIELDS: dict[str, tuple[str, ...]] = {
    "first_name": ("firstname", "givenname", "forename"),
    "last_name": ("lastname", "surname", "familyname"),
    "address": ("address", "homeaddress", "streetaddress"),
    "date_of_birth": ("dateofbirth", "dob", "birthdate"),
    "phone": ("phone", "phonenumber", "telephone", "mobile"),
    "email": ("email", "emailaddress"),
}
ALIAS = {a: f for f, aliases in FIELDS.items() for a in aliases}
REQUIRED = ("first_name", "last_name", "date_of_birth")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
DOB_FORMATS = ("%m/%d/%Y", "%Y-%m-%d")  # US style first; extend per region
SYNC_MAX_BYTES = 10 * 1024 * 1024
SYNC_SUFFIXES = {".jpg", ".jpeg", ".png", ".pdf", ".tif", ".tiff"}
# Textract errors that no retry can fix -> stub item + ack (access/throttling errors stay retryable)
TERMINAL_TEXTRACT = {"UnsupportedDocumentException", "BadDocumentException", "DocumentTooLargeException"}


def norm_label(text: str) -> str:
    """'E-mail:' -> 'email', 'Date of Birth:' -> 'dateofbirth'."""
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def _error_code(exc: Exception) -> str:
    """botocore ClientError code, read duck-typed so tests need no botocore. "" for anything else."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return str(error.get("Code") or "") if isinstance(error, dict) else ""


# ---------- SQS message -> S3 objects ----------

def s3_objects(sqs_record: dict) -> list[dict]:
    """S3 objects created in one SQS message. Raises ValueError on an unknown body so it goes to the DLQ."""
    body = json.loads(sqs_record["body"])
    if isinstance(body, dict) and "Records" not in body and "Message" in body:  # S3 -> SNS -> SQS wraps it
        body = json.loads(body["Message"])
    if not isinstance(body, dict):
        raise ValueError("message body is not a JSON object")
    if body.get("Event") == "s3:TestEvent":
        return []
    if "Records" not in body:
        raise ValueError("message is not an S3 event notification")
    out = []
    for rec in body["Records"]:
        if not rec.get("eventName", "").startswith("ObjectCreated"):
            continue
        obj = rec["s3"]["object"]
        key = unquote_plus(obj["key"])
        if key.endswith("/"):  # console "Create folder" placeholder
            continue
        out.append({
            "bucket": rec["s3"]["bucket"]["name"],
            "key": key,
            "version_id": obj.get("versionId"),
            "etag": obj.get("eTag", ""),
            "event_time": rec.get("eventTime", ""),
        })
    return out


def record_id(obj: dict) -> str:
    """Same object version -> same id, so redelivery is a no-op write. Both versionId and ETag go in: a bucket
    with versioning suspended reports versionId "null" for every overwrite, and only the ETag tells them apart."""
    ver = f"{obj.get('version_id') or ''}|{obj.get('etag') or ''}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"s3://{obj['bucket']}/{obj['key']}?v={ver}"))


# ---------- Textract blocks -> fields ----------

def extract_pairs(blocks: list[dict]) -> list[dict]:
    """KEY_VALUE_SET blocks -> [{key, value, confidence, page}]; checkbox values become SELECTED/NOT_SELECTED.

    confidence = min over the key/value blocks and every WORD/SELECTION_ELEMENT under them, so one
    badly read handwritten word lowers the field.
    """
    by_id = {b["Id"]: b for b in blocks}

    def child_text(block: dict) -> tuple[str, float]:
        parts, conf = [], block.get("Confidence", 0.0)
        for rel in block.get("Relationships", []):
            if rel["Type"] != "CHILD":
                continue
            for cid in rel["Ids"]:
                child = by_id.get(cid, {})
                if child.get("BlockType") == "WORD":
                    parts.append(child["Text"])
                elif child.get("BlockType") == "SELECTION_ELEMENT":
                    parts.append(child["SelectionStatus"])
                else:
                    continue
                conf = min(conf, child.get("Confidence", conf))
        return " ".join(parts), conf

    pairs = []
    for b in blocks:
        if b.get("BlockType") != "KEY_VALUE_SET" or "KEY" not in b.get("EntityTypes", []):
            continue
        key_text, conf = child_text(b)
        value_parts = []
        for rel in b.get("Relationships", []):
            if rel["Type"] != "VALUE":
                continue
            for vid in rel["Ids"]:
                if vid in by_id:
                    text, vconf = child_text(by_id[vid])
                    value_parts.append(text)
                    conf = min(conf, vconf)
        pairs.append({"key": key_text.strip(), "value": " ".join(value_parts).strip(),
                      "confidence": conf, "page": b.get("Page", 1)})
    return pairs


def build_record(pairs: list[dict], min_confidence: float = 80.0) -> tuple[dict, list[str]]:
    """Map pairs onto FIELDS and validate. Returns (record, issues).

    An empty value is filled from a later page; two different non-empty values (e.g. a co-applicant
    section on page 2) keep the first and add ``conflict:<field>`` for review.
    """
    found: dict[str, tuple[str, float]] = {}
    conflicts: set[str] = set()
    options: list[str] = []
    for p in sorted(pairs, key=lambda p: p["page"]):
        if p["value"] in ("SELECTED", "NOT_SELECTED"):
            label = p["key"].rstrip(": ")
            if p["value"] == "SELECTED" and label:
                options.append(label)
            continue
        field = ALIAS.get(norm_label(p["key"]))
        if not field:
            continue
        prev = found.get(field)
        if prev is None or (not prev[0] and p["value"]):
            found[field] = (p["value"], p["confidence"])
        elif p["value"] and p["value"] != prev[0]:
            conflicts.add(field)

    record: dict = {f: found.get(f, ("", 0.0))[0] for f in FIELDS}
    record["options"] = options
    issues = [f"low_confidence:{f}:{c:.0f}" for f, (v, c) in found.items() if v and c < min_confidence]
    issues += [f"conflict:{f}" for f in sorted(conflicts)]
    issues += [f"missing:{f}" for f in REQUIRED if not record[f]]
    issues += validate(record)
    return record, issues


def validate(record: dict) -> list[str]:
    issues = []
    if record["email"] and not EMAIL_RE.match(record["email"]):
        issues.append("invalid:email")
    if record["phone"] and not 10 <= len(re.sub(r"\D", "", record["phone"])) <= 15:
        issues.append("invalid:phone")
    if record["date_of_birth"]:
        dob = _parse_date(record["date_of_birth"])
        if dob is None or not date(1900, 1, 1) <= dob <= date.today():
            issues.append("invalid:date_of_birth")
    return issues


def _parse_date(text: str) -> date | None:
    for fmt in DOB_FORMATS:
        try:
            return datetime.strptime(text.replace(" ", ""), fmt).date()
        except ValueError:
            pass
    return None


# ---------- DynamoDB ----------

ITEM_ATTRS = set(FIELDS) | {"id", "source", "processed_at", "options", "option", "issues", "needs_review"}


def table_key(rid: str, obj: dict, sort_key: str) -> dict:
    key = {"id": {"S": rid}}
    if sort_key:  # PK id + SK schema: version and ETag, identical on every delivery (eventTime isn't)
        key[sort_key] = {"S": f"{obj.get('version_id') or '-'}:{obj.get('etag') or '-'}"}
    return key


def to_item(key: dict, source: str, record: dict, issues: list[str]) -> dict:
    item = {f: {"S": record[f]} for f in FIELDS}
    item.update(key)
    item.update({
        "source": {"S": source},
        "processed_at": {"S": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "options": {"L": [{"S": o} for o in record["options"]]},
        "option": {"S": ", ".join(record["options"])},  # single string for readers that expect one option
        "issues": {"L": [{"S": i} for i in issues]},
        "needs_review": {"BOOL": bool(issues)},
    })
    return item


def put_once(dynamodb, table: str, item: dict) -> bool:
    """Conditional put; False when the key already exists (a redelivered message racing another)."""
    try:
        dynamodb.put_item(TableName=table, Item=item, ConditionExpression="attribute_not_exists(id)")
        return True
    except Exception as exc:
        if _error_code(exc) == "ConditionalCheckFailedException":
            return False
        raise


# ---------- Lambda ----------

@cache
def _client(name: str, region: str | None = None):
    import boto3  # lazy: offline CLI / tests don't need boto3
    return boto3.client(name, region_name=region)


def process_object(obj: dict, textract, dynamodb, cfg: dict) -> str:
    rid = record_id(obj)
    key = table_key(rid, obj, cfg["sort_key"])
    # Query on the partition key alone, strongly consistent, so a second delivery right after the first is seen
    seen = dynamodb.query(TableName=cfg["table"], KeyConditionExpression="#i = :id", Limit=1, ConsistentRead=True,
                          ProjectionExpression="#i", ExpressionAttributeNames={"#i": "id"},
                          ExpressionAttributeValues={":id": {"S": rid}})
    if seen.get("Items"):
        LOG.info("id=%s already stored; Textract skipped", rid)
        return rid
    s3obj = {"Bucket": obj["bucket"], "Name": obj["key"]}
    if obj.get("version_id"):
        s3obj["Version"] = obj["version_id"]
    try:
        resp = textract.analyze_document(Document={"S3Object": s3obj}, FeatureTypes=["FORMS"])
        record, issues = build_record(extract_pairs(resp["Blocks"]), cfg["min_confidence"])
    except Exception as exc:
        if _error_code(exc) not in TERMINAL_TEXTRACT:
            raise  # transient / access problems: retry, then DLQ
        record, issues = build_record([], cfg["min_confidence"])
        issues.insert(0, f"unprocessable:{_error_code(exc)}")
    written = put_once(dynamodb, cfg["table"], to_item(key, f"s3://{obj['bucket']}/{obj['key']}", record, issues))
    LOG.info("id=%s written=%s needs_review=%s issues=%s", rid, written, bool(issues), issues)  # no values: PII
    return rid


def lambda_handler(event: dict, context=None, textract=None, dynamodb=None) -> dict:
    cfg = {"table": os.environ["TABLE_NAME"],
           "min_confidence": float(os.environ.get("MIN_CONFIDENCE", "80")),
           "sort_key": os.environ.get("SORT_KEY", "")}
    if cfg["sort_key"] in ITEM_ATTRS:
        raise ValueError(f"SORT_KEY={cfg['sort_key']!r} would overwrite an item attribute")
    textract = textract or _client("textract")
    dynamodb = dynamodb or _client("dynamodb")
    records = event.get("Records", [])
    failures = []
    for rec in records:
        try:
            for obj in s3_objects(rec):
                process_object(obj, textract, dynamodb, cfg)
        except Exception:
            LOG.exception("message %s failed; it will be retried, then dead-lettered", rec.get("messageId"))
            failures.append({"itemIdentifier": rec["messageId"]})
    if failures:
        LOG.error("%d of %d messages failed", len(failures), len(records))
        if os.environ.get("PARTIAL_BATCH_RESPONSE", "").lower() != "true":
            # Without ReportBatchItemFailures on the mapping, a normal return deletes the whole batch.
            raise RuntimeError(f"{len(failures)} message(s) failed; retrying the whole batch (writes are idempotent)")
    return {"batchItemFailures": failures}


# ---------- CLI ----------

def mask(value: str) -> str:
    return "<set>" if value else ""


def _report(resp: object, min_confidence: float, show_values: bool) -> int:
    if not isinstance(resp, dict) or not isinstance(resp.get("Blocks"), list):
        print("error: not a Textract AnalyzeDocument response (no Blocks list)", file=sys.stderr)
        return 2
    pairs = extract_pairs(resp["Blocks"])
    record, issues = build_record(pairs, min_confidence)
    shown = {k: (v if show_values or k == "options" else mask(v)) for k, v in record.items()}
    print(json.dumps({"pairs": len(pairs), "record": shown, "issues": issues,
                      "needs_review": bool(issues)}, indent=2, ensure_ascii=False))
    return 1 if issues else 0


def _analyze(args: argparse.Namespace, ap: argparse.ArgumentParser) -> dict:
    if args.s3:
        m = re.match(r"^s3://([^/]+)/(.+)$", args.s3)
        if not m:
            ap.error("--s3 must look like s3://bucket/key")
        doc = {"S3Object": {"Bucket": m[1], "Name": m[2]}}
    else:
        path = Path(args.file)
        if path.suffix.lower() not in SYNC_SUFFIXES:
            ap.error(f"unsupported file type {path.suffix!r}; sync API takes {sorted(SYNC_SUFFIXES)}")
        if not path.is_file():
            ap.error(f"no such file: {path}")
        if path.stat().st_size > SYNC_MAX_BYTES:
            ap.error("file over 10 MB; upload to S3 and use --s3")
        doc = {"Bytes": path.read_bytes()}
    resp = _client("textract", args.region).analyze_document(Document=doc, FeatureTypes=["FORMS"])
    if args.save_response:
        # created 0600 from the start (POSIX); Windows ignores the mode, so rely on the folder's ACL there
        fd = os.open(args.save_response, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(resp, fh, default=str)
        print(f"warning: {args.save_response} holds the full unmasked OCR text (PII); delete it when done",
              file=sys.stderr)
    return resp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--min-confidence", type=float, default=80.0)
    ap.add_argument("--show-values", action="store_true", help="print field values (PII) unmasked")
    ap.add_argument("--region", help="AWS region for analyze (default: profile/env)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract", help="parse a saved AnalyzeDocument FORMS response")
    ex.add_argument("response_json")
    an = sub.add_parser("analyze", help="call Textract AnalyzeDocument FORMS (needs AWS credentials)")
    src = an.add_mutually_exclusive_group(required=True)
    src.add_argument("--s3")
    src.add_argument("--file")
    an.add_argument("--save-response", help="also write the raw response JSON (unmasked; chmod 600)")
    args = ap.parse_args(argv)
    if not 0 <= args.min_confidence <= 100:
        ap.error("--min-confidence must be 0..100")
    try:
        if args.cmd == "extract":   # -sig: PowerShell redirection can add a BOM
            resp = json.loads(Path(args.response_json).read_text(encoding="utf-8-sig"))
        else:
            resp = _analyze(args, ap)
        # inside the try: malformed blocks (no Id, no Type) must exit 2, not crash with Python's exit 1,
        # which would read as "needs review"
        return _report(resp, args.min_confidence, args.show_values)
    except Exception as exc:  # bad path, bad JSON, credentials, AWS errors: 2, distinct from "needs review" (1)
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
