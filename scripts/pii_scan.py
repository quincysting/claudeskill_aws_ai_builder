"""PII checks for data pipelines: find PII a masking job left behind, scrub a sample file, and audit the
encryption settings of a Glue pipeline: for example a Glue Detect Sensitive Data job that masks SSNs only, or
card logs loaded into a database.

Commands:
  scan       scan CSV or Parquet and report PII per column.
             --mode raw: compare what is found with the Glue detection_parameters (a config gap check on the
             input: "the job won't mask EMAIL in personal_email"). Only REDACT, PARTIAL_REDACT and SHA256_HASH
             count, for the columns their sourceColumns and sourceColumnsToExclude select.
             --mode masked (default): any PII still detectable in the output is a leak, whatever the job claims
             to handle. --redacted COL=TEXT asserts a column holds only the redaction text or nulls.
  scrub      CSV to CSV: drop columns, redact SSNs to XXX-XX-XXXX (also bare, space or dot forms in SSN-named
             columns), mask Luhn-valid card numbers to their last four digits (separators kept). Use it on a sample before it goes near the lake, or to compute what
             the job should output.
  audit-glue findings from saved API output: `aws s3api get-bucket-encryption`, `aws glue
             get-security-configuration`, `aws glue get-job`, `aws glue get-connection` (without --hide-password,
             so a stored password shows up).

Detectors: USA_SSN (dashed always; bare, space or dot forms only in SSN-named columns; SSA validity rules),
EMAIL, CREDIT_CARD (Luhn over 13 to 19 digits in card-shaped groups, first digit 2 to 6), PHONE_NUMBER (NANP
with separators; bare 10 digits only in phone-named columns), IP_ADDRESS (IPv4). Header hints add PERSON_NAME,
DATE_OF_BIRTH and ADDRESS, which patterns can't find in values. DATE_OF_BIRTH and ADDRESS have no Glue managed
type: drop or transform them outside Detect Sensitive Data, or accept a reviewed column with --allow.
Limits: names in a column with a neutral header aren't found, bank account numbers aren't detected, and
values that exist only in Hive partition directory names (ssn=.../part.parquet) aren't scanned.

Python 3.10+, standard library; Parquet input needs pandas with pyarrow.
Exit codes: 0 clean (scrub: written), 1 leak or findings, 2 bad arguments or unreadable input.
Test: python -m pytest -q test_pii_scan.py

    python pii_scan.py scan raw.csv --mode raw --glue-params detection_parameters.json
    python pii_scan.py scan masked_parquet_dir/ --redacted ssn="###-##-####" --allow city
    python pii_scan.py scrub --in sample.csv --out clean.csv --drop name email dob
    python pii_scan.py audit-glue --bucket-encryption enc.json --kms-key-arn arn:aws:kms:...:key/... \\
        --security-config sc.json --job job.json --expected-config pipeline-sc --connection conn.json
"""
from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import os
import re
import sys
from collections import Counter, defaultdict
from typing import Iterable

SSN_DASHED = re.compile(r"(?<!\d)(?<!\d-)(\d{3})-(\d{2})-(\d{4})(?!-?\d)")
SSN_LOOSE = re.compile(r"(?<!\d)(\d{3})[ .]?(\d{2})[ .]?(\d{4})(?!\d)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
DIGIT_RUN = re.compile(r"\d[\d -]*\d")
PAN_RUN = re.compile(r"\d(?:[ -]*\d)*")  # digits joined by spaces or dashes: "4111  1111 - 1111 1111"
PHONE_SEP = re.compile(r"(?<!\d)(?<!\d-)(?:\+?1[ .-])?(?:\(([2-9]\d{2})\) ?|([2-9]\d{2})[ .-])([2-9]\d{2})[ .-](\d{4})(?!-?\d)")
PHONE_E164 = re.compile(r"\+1[2-9]\d{2}[2-9]\d{6}(?!\d)")
PHONE_BARE = re.compile(r"(?<!\d)(?:\+?1)?[2-9]\d{2}[2-9]\d{6}(?!\d)")
CARD_SHAPES = {(4, 4, 4, 4), (4, 6, 5), (4, 6, 4), (4, 4, 4, 4, 3)} | {(4, 4, 4, n) for n in range(1, 8)}
IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
SSN_MASK = "XXX-XX-XXXX"

GLUE_TYPES = {"USA_SSN", "EMAIL", "CREDIT_CARD", "PHONE_NUMBER", "IP_ADDRESS", "PERSON_NAME"}
HINT_ONLY = {"DATE_OF_BIRTH", "ADDRESS"}  # no Glue managed data type
NAME_QUALIFIERS = {"company", "file", "user", "host", "bucket", "table", "column", "product", "domain", "card", "brand",
                   "street", "city", "country", "job", "type"}
ADDR_QUALIFIERS = {"email", "e", "ip", "mac", "web", "wallet", "type"}
CRED_ARG = re.compile(r"pass|pwd|secret|token|api[_-]?key|credential", re.I)
SECRET_REF = re.compile(r"secret[_-]?(name|id|arn)$", re.I)  # --secret_name and the like is the compliant pattern


def valid_ssn(area: str, group: str, serial: str) -> bool:
    """SSA rules: area not 000, 666 or 900-999; group not 00; serial not 0000."""
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card_in(value: str) -> bool:
    """Luhn-valid card: one unseparated 13-19 digit group, or groups shaped like a card (4-4-4-4, Amex 4-6-5...).
    Card numbers start with 2-6, which also drops epoch-millisecond timestamps (they start with 1 until 2033)."""
    for run in DIGIT_RUN.finditer(value):
        groups = re.split(r"[ -]+", run.group())
        for i in range(len(groups)):
            for j in range(i + 1, min(i + 5, len(groups)) + 1):
                parts = groups[i:j]
                shape = tuple(len(g) for g in parts)
                digits = "".join(parts)
                if ((len(parts) == 1 and 13 <= len(digits) <= 19) or shape in CARD_SHAPES) \
                        and digits[0] in "23456" and len(set(digits)) > 1 and luhn_ok(digits):
                    return True
    return False


def detect(value: str, hints: Iterable[str] = ()) -> set[str]:
    """Entity types found in one cell. Column hints turn on the looser SSN and phone forms."""
    found: set[str] = set()
    if any(valid_ssn(*m.groups()) for m in SSN_DASHED.finditer(value)):
        found.add("USA_SSN")
    elif "USA_SSN" in hints and any(valid_ssn(*m.groups()) for m in SSN_LOOSE.finditer(value)):
        found.add("USA_SSN")
    if EMAIL_RE.search(value):
        found.add("EMAIL")
    if _card_in(value):
        found.add("CREDIT_CARD")
    if PHONE_SEP.search(value) or PHONE_E164.search(value) or ("PHONE_NUMBER" in hints and PHONE_BARE.search(value)):
        found.add("PHONE_NUMBER")
    for m in IPV4_RE.finditer(value):
        try:
            ipaddress.IPv4Address(m.group())
            found.add("IP_ADDRESS")
        except ValueError:
            pass
    return found


def _words(col: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", col)  # camelCase -> camel_Case
    return [w for w in re.split(r"[^a-z0-9]+", spaced.lower()) if w]


def header_hints(columns: Iterable[str]) -> dict[str, set[str]]:
    """Column -> hinted entity types."""
    hints: dict[str, set[str]] = {}
    for col in columns:
        words = _words(col)
        joined = "".join(words)
        found = set()
        if "ssn" in words or "socialsecurity" in joined:
            found.add("USA_SSN")
        if any(w in ("phone", "telephone", "tel") for w in words) or "phonenumber" in joined:
            found.add("PHONE_NUMBER")
        if (joined in ("fname", "lname") or any(w in ("firstname", "lastname", "fullname", "surname") for w in words)
                or ("name" in words and not NAME_QUALIFIERS & set(words))
                or re.search(r"(first|last|full)name", joined)):
            found.add("PERSON_NAME")
        if "dob" in words or "birth" in joined:
            found.add("DATE_OF_BIRTH")
        if ((any(re.fullmatch(r"(address|addr|street)\d*", w) for w in words) and not ADDR_QUALIFIERS & set(words))
                or any(w in ("zip", "zipcode", "postcode", "postal") for w in words)):
            found.add("ADDRESS")
        if found:
            hints[col] = found
    return hints


def scan(columns: list[str], rows: Iterable[list], redacted: dict[str, str] | None = None) -> dict:
    """Per-column detections, header hints and redaction violations. Nulls and "" count as redacted."""
    redacted = redacted or {}
    missing = sorted(set(redacted) - set(columns))
    if missing:
        raise ValueError(f"--redacted column(s) not in the data: {', '.join(missing)} (columns: {', '.join(columns)})")
    hints = header_hints(columns)
    counts: dict[str, Counter] = defaultdict(Counter)
    not_redacted: Counter = Counter()
    total = 0
    for row in rows:
        total += 1
        for col, val in zip(columns, row):
            text = "" if val is None else str(val)
            for entity in detect(text, hints.get(col, set())):
                counts[col][entity] += 1
            if col in redacted and text not in ("", redacted[col]):
                not_redacted[col] += 1
    return {"rows": total, "columns": columns, "detections": {c: dict(v) for c, v in counts.items()},
            "hints": {c: e for c, e in hints.items() if c not in redacted}, "not_redacted": dict(not_redacted)}


MASKING_ACTIONS = {"REDACT", "PARTIAL_REDACT", "SHA256_HASH"}  # DETECT only adds a findings column


def check_glue_params(params: object) -> dict:
    """detection_parameters: {ENTITY: [{"action": ..., "sourceColumns": [...], "sourceColumnsToExclude": [...]}]}.
    ValueError for any other shape, so a malformed config never reads as coverage."""
    if not isinstance(params, dict):
        raise ValueError("detection_parameters must be a JSON object keyed by entity type")
    for entity, specs in params.items():
        if not isinstance(specs, list) or not all(isinstance(x, dict) and isinstance(x.get("action"), str)
                                                  for x in specs):
            raise ValueError(f"detection_parameters[{entity!r}] must be a list of objects with an action")
        for x in specs:
            for key in ("sourceColumns", "sourceColumnsToExclude"):
                if key in x and not (isinstance(x[key], list) and all(isinstance(c, str) for c in x[key])):
                    raise ValueError(f"detection_parameters[{entity!r}] {key} must be a list of column names")
    return params


def masked_by(params: dict, entity: str, column: str) -> bool:
    """True if a REDACT, PARTIAL_REDACT or SHA256_HASH action for entity applies to column. An action with
    neither sourceColumns nor sourceColumnsToExclude applies to every column."""
    for spec in params.get(entity) or []:
        if spec.get("action") not in MASKING_ACTIONS:
            continue
        if "sourceColumns" in spec and column not in spec["sourceColumns"]:
            continue
        if column in spec.get("sourceColumnsToExclude", []):
            continue
        return True
    return False


def leaks(result: dict, mode: str, glue_params: dict | None = None, allow: Iterable[str] = ()) -> list[str]:
    """raw: entity types the masking config doesn't mask in the column where they were found. masked: any PII
    still present."""
    allow = set(allow)
    by_entity: dict[str, set[str]] = defaultdict(set)
    for source in (result["detections"], result["hints"]):
        for col, found in source.items():
            if col not in allow:
                for e in found:
                    by_entity[e].add(col)
    msgs = []
    params = glue_params or {}
    for entity in sorted(by_entity):
        cols = sorted(by_entity[entity])
        if mode == "raw":
            cols = [c for c in cols if not masked_by(params, entity, c)]
            if not cols:
                continue
            why = ("has no Glue managed type; drop or transform it outside Detect Sensitive Data"
                   if entity in HINT_ONLY else "is not masked by the masking config" if entity in params
                   else "is not in the masking config")
        else:
            why = "is still present in the masked output"
        msgs.append(f"{entity} in {', '.join(cols)} {why}")
    for col, n in sorted(result["not_redacted"].items()):
        msgs.append(f"{col}: {n} of {result['rows']} values are neither null nor the redaction text")
    return msgs


def read_table(path: str) -> tuple[list[str], list[list]]:
    """Header and rows. A CSV needs a unique header and equal-length rows. Parquet: a file or a directory."""
    if os.path.isdir(path) or path.lower().endswith(".parquet"):
        import pandas as pd  # only Parquet needs it
        files = ([path] if not os.path.isdir(path) else
                 sorted(os.path.join(r, f) for r, _, fs in os.walk(path) for f in fs if not f.startswith(("_", "."))))
        if not files:
            raise ValueError(f"no Parquet files under {path}")
        columns: list[str] = []
        rows: list[list] = []
        for f in files:  # per file, so schema drift between part files can't hide a column
            try:
                df = pd.read_parquet(f)
            except Exception as exc:  # pyarrow raises several non-ValueError types
                raise ValueError(f"{f}: {exc}") from exc
            df = df.astype(object).where(df.notna(), None)
            cols = [str(c) for c in df.columns]
            if len(set(cols)) != len(cols):
                raise ValueError(f"{f}: duplicate column names")
            columns += [c for c in cols if c not in columns]
            rows += [[dict(zip(cols, r)).get(c) for c in columns] for r in df.values.tolist()]
        rows = [r + [None] * (len(columns) - len(r)) for r in rows]
        if not columns:
            raise ValueError(f"{path} has no columns")
        return columns, rows
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            raise ValueError(f"{path} is empty")
        dupes = sorted({h for h in header if header.count(h) > 1})
        if dupes:
            raise ValueError(f"duplicate column name(s): {', '.join(dupes)}")
        rows = []
        for line_no, row in enumerate(reader, start=2):
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError(f"line {line_no}: {len(row)} fields, header has {len(header)}")
            rows.append(row)
        return header, rows


# ---------------------------------------------------------------- scrub

def mask_pans(run: str) -> tuple[str, int]:
    """Mask every Luhn-valid 13-19 digit window in a digit run, keeping each window's last four digits.

    Windows, not the whole run: in "id 99 4111111111111111" the run is 18 digits and fails Luhn, but the card
    inside it doesn't. Returns (masked run, masked groups)."""
    # ponytail: no first-digit or shape check, so about 1 in 10 long numeric IDs or timestamps gets partly
    # masked too, and it's O(7 x run length) Luhn checks. Over-masking is the safe side for card logs.
    pos = [i for i, ch in enumerate(run) if ch.isdigit()]
    digits = "".join(run[i] for i in pos)
    hide: set[int] = set()
    for start in range(len(digits) - 12):
        for n in range(13, min(19, len(digits) - start) + 1):
            if luhn_ok(digits[start:start + n]):
                hide.update(range(start, start + n - 4))
    if not hide:
        return run, 0
    hidden_chars = {pos[i] for i in hide}
    return "".join("*" if i in hidden_chars else ch for i, ch in enumerate(run)), sum(1 for i in hide if i - 1 not in hide)


def scrub_value(value: str, hints: Iterable[str] = ()) -> tuple[str, int, int]:
    """(scrubbed, SSN count, card count). "4111 1111 1111 1111" -> "**** **** **** 1111". With the USA_SSN hint
    (an SSN-named column), bare, space and dot forms are redacted too, as `detect` finds them there."""
    ssns = 0

    def _ssn(m: re.Match) -> str:
        nonlocal ssns
        if not valid_ssn(*m.groups()):
            return m.group()
        ssns += 1
        return SSN_MASK

    out = SSN_DASHED.sub(_ssn, value)
    if "USA_SSN" in hints:
        out = SSN_LOOSE.sub(_ssn, out)
    pans = 0

    def _pan(m: re.Match) -> str:
        nonlocal pans
        masked, n = mask_pans(m.group())
        pans += n
        return masked

    return PAN_RUN.sub(_pan, out), ssns, pans


def _norm(header: str) -> str:
    return header.strip().lower()


def scrub_rows(rows: Iterable[dict], drop: set[str]) -> tuple[list[dict], dict[str, int]]:
    """drop: lower-case column names. Values in extra, unnamed CSV columns (key None) are dropped too."""
    stats = {"rows": 0, "ssn": 0, "pan": 0}
    out = []
    hints: dict[str, set[str]] = {}
    for row in rows:
        clean = {}
        for key, value in row.items():
            if key is None or _norm(key) in drop:
                continue
            if key not in hints:
                hints[key] = header_hints([key]).get(key, set())
            clean[key], s, p = scrub_value(value or "", hints[key])
            stats["ssn"] += s
            stats["pan"] += p
        out.append(clean)
        stats["rows"] += 1
    return out, stats


def scrub_file(src: str, dst: str, drop: Iterable[str]) -> dict[str, int]:
    drop_set = {_norm(d) for d in drop}
    with open(src, newline="", encoding="utf-8-sig") as f:  # -sig: Excel CSVs start with a BOM
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        dupes = sorted({h for h in header if header.count(h) > 1})
        if dupes:  # DictReader would keep only the last of them
            raise ValueError(f"duplicate column name(s): {', '.join(dupes)}")
        rows, stats = scrub_rows(reader, drop_set)  # read fully before opening dst, so src == dst is safe
        fields = [h for h in (reader.fieldnames or []) if _norm(h) not in drop_set]
    with open(dst, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return stats


# ---------------------------------------------------------------- audit-glue

def _key_ref(key: str) -> str:
    """Comparable KMS key reference: key ARN or bare key ID -> "key/<id>", alias name or ARN -> "alias/<name>"."""
    for kind in ("alias/", "key/"):  # alias first: an alias name may itself contain "key/"
        if kind in key:
            return kind + key.split(kind, 1)[1]
    return "key/" + key


def audit_bucket(enc: dict, kms_key: str | None = None) -> list[str]:
    """get-bucket-encryption output. kms_key: the expected key ARN, key ID, or alias/aws/s3. Keys are compared by
    ID; an alias isn't resolved, so pass the form the bucket shows."""
    rules = (enc.get("ServerSideEncryptionConfiguration") or {}).get("Rules") or []
    if not rules:
        return ["bucket: no default encryption rule"]
    sse = rules[0].get("ApplyServerSideEncryptionByDefault") or {}
    out = []
    key = sse.get("KMSMasterKeyID")
    if sse.get("SSEAlgorithm") not in ("aws:kms", "aws:kms:dsse"):
        out.append(f"bucket: default encryption is {sse.get('SSEAlgorithm')}, not SSE-KMS")
    elif kms_key and key is None and _key_ref(kms_key) != "alias/aws/s3":
        out.append(f"bucket: no KMS key ID set (S3 uses the aws/s3 key), expected {kms_key}"
                   " (pass alias/aws/s3 to accept the AWS managed key)")
    elif kms_key and key is not None and _key_ref(key) != _key_ref(kms_key):
        out.append(f"bucket: KMS key {key} is not {kms_key}")
    if sse.get("SSEAlgorithm") == "aws:kms" and not rules[0].get("BucketKeyEnabled"):
        out.append("bucket: S3 Bucket Key off (every object read and write calls KMS)")
    return out


def audit_security_config(sc: dict) -> list[str]:
    """get-security-configuration output."""
    cfg = (sc.get("SecurityConfiguration") or sc).get("EncryptionConfiguration") or {}
    out = []
    s3 = (cfg.get("S3Encryption") or [{}])[0] or {}
    if s3.get("S3EncryptionMode") != "SSE-KMS":
        out.append(f"security config: S3 encryption is {s3.get('S3EncryptionMode', 'DISABLED')}, not SSE-KMS")
    elif not s3.get("KmsKeyArn"):
        out.append("security config: SSE-KMS without a KMS key ARN")
    if (cfg.get("CloudWatchEncryption") or {}).get("CloudWatchEncryptionMode", "DISABLED") == "DISABLED":
        out.append("security config: CloudWatch Logs not KMS-encrypted (job error logs can contain record values)")
    if (cfg.get("JobBookmarksEncryption") or {}).get("JobBookmarksEncryptionMode", "DISABLED") == "DISABLED":
        out.append("security config: job bookmarks not encrypted")
    return out


def audit_job(job: dict, expected_config: str | None = None) -> list[str]:
    """get-job output. The credential check looks at argument names only, never values."""
    j = job.get("Job") or job
    out = []
    sc = j.get("SecurityConfiguration")
    if not sc:
        out.append(f"job {j.get('Name')}: no security configuration")
    elif expected_config and sc != expected_config:
        out.append(f"job {j.get('Name')}: security configuration {sc}, expected {expected_config}")
    names = {*(j.get("DefaultArguments") or {}), *(j.get("NonOverridableArguments") or {})}
    leaked = sorted(k for k in names if CRED_ARG.search(k) and not SECRET_REF.search(k))
    if leaked:
        out.append(f"job {j.get('Name')}: credential-looking job arguments {leaked}")
    return out


def audit_connection(conn: dict) -> list[str]:
    """get-connection output, fetched without --hide-password so a stored PASSWORD shows up."""
    c = conn.get("Connection") or conn
    props = c.get("ConnectionProperties") or {}
    out = []
    secret = props.get("SECRET_ID") or (c.get("AuthenticationConfiguration") or {}).get("SecretArn")
    if "PASSWORD" in props or "ENCRYPTED_PASSWORD" in props:
        out.append(f"connection {c.get('Name')}: password stored on the connection; use SECRET_ID")
    elif "USERNAME" in props and not secret:
        out.append(f"connection {c.get('Name')}: USERNAME without SECRET_ID, so a password is probably stored "
                   "(get-connection --hide-password hides it); use SECRET_ID")
    if c.get("ConnectionType", "JDBC") == "JDBC" and str(props.get("JDBC_ENFORCE_SSL", "false")).lower() != "true":
        out.append(f"connection {c.get('Name')}: JDBC_ENFORCE_SSL not set (Require SSL connection is off)")
    return out


def _load_json(path: str | None) -> dict | None:
    if not path:
        return None
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object from the AWS API")
    return data


# ---------------------------------------------------------------- CLI

def _kv(text: str) -> tuple[str, str]:
    col, sep, val = text.partition("=")
    if not sep or not col:
        raise argparse.ArgumentTypeError(f"expected COLUMN=TEXT, got {text!r}")
    return col, val


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="PII checks for data pipelines.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="find PII left in a CSV or Parquet table")
    s.add_argument("data", help="CSV with a header row, a .parquet file, or a directory of Parquet files")
    s.add_argument("--mode", choices=("raw", "masked"), default="masked",
                   help="raw: compare the input with --glue-params; masked (default): any PII left is a leak")
    s.add_argument("--glue-params", help="JSON file with the Glue detection_parameters (raw mode)")
    s.add_argument("--redacted", action="append", type=_kv, default=[],
                   help="COLUMN=TEXT: every value in COLUMN must be null or TEXT (repeatable)")
    s.add_argument("--allow", action="append", default=[], help="a column reviewed and accepted (repeatable)")
    c = sub.add_parser("scrub", help="drop columns, redact SSNs and mask card numbers in a CSV")
    c.add_argument("--in", dest="src", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--drop", nargs="*", default=[], help="column names to drop (case-insensitive)")
    a = sub.add_parser("audit-glue", help="audit saved bucket, Glue security configuration, job and connection JSON")
    a.add_argument("--bucket-encryption")
    a.add_argument("--kms-key-arn", help="expected key: key ARN, key ID, or alias/aws/s3")
    a.add_argument("--security-config")
    a.add_argument("--job")
    a.add_argument("--expected-config", help="security configuration name the job should use")
    a.add_argument("--connection")
    return ap


def _cmd_scan(args: argparse.Namespace) -> int:
    params = None
    if args.glue_params:
        with open(args.glue_params, encoding="utf-8-sig") as fh:
            params = check_glue_params(json.load(fh))
    elif args.mode == "raw":
        raise ValueError("--mode raw needs --glue-params")
    columns, rows = read_table(args.data)
    unknown = sorted(set(args.allow) - set(columns))
    if unknown:
        raise ValueError(f"--allow column(s) not in the data: {', '.join(unknown)}")
    result = scan(columns, rows, dict(args.redacted))
    print(f"mode={args.mode} rows={result['rows']} columns={len(result['columns'])}")
    for col in result["columns"]:
        found = result["detections"].get(col, {})
        hint = sorted(result["hints"].get(col, ()))
        if found or hint:
            print(f"  {col}: {', '.join([f'{e}={n}' for e, n in sorted(found.items())] + [f'hint:{h}' for h in hint])}")
    if params is not None and args.mode == "masked":
        print("note: --glue-params is ignored in masked mode (any PII left is a leak)")
    if args.allow:
        print(f"note: allowed without checks: {', '.join(sorted(args.allow))}")
    if params is not None and (unknown_types := sorted(set(params) - GLUE_TYPES)):
        print(f"note: params types this tool doesn't detect: {', '.join(unknown_types)}")
    problems = leaks(result, args.mode, params, args.allow)
    for msg in problems:
        print(f"LEAK: {msg}")
    return 1 if problems else 0


def _cmd_audit(args: argparse.Namespace) -> int:
    if not any((args.bucket_encryption, args.security_config, args.job, args.connection)):
        raise ValueError("give at least one of --bucket-encryption, --security-config, --job, --connection")
    findings = []
    if (b := _load_json(args.bucket_encryption)) is not None:
        findings += audit_bucket(b, args.kms_key_arn)
    if (sc := _load_json(args.security_config)) is not None:
        findings += audit_security_config(sc)
    if (j := _load_json(args.job)) is not None:
        findings += audit_job(j, args.expected_config)
    if (c := _load_json(args.connection)) is not None:
        findings += audit_connection(c)
    print("\n".join(findings) or "no findings")
    return 1 if findings else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "scan":
            return _cmd_scan(args)
        if args.cmd == "scrub":
            print(json.dumps(scrub_file(args.src, args.out, args.drop)))
            return 0
        return _cmd_audit(args)
    except Exception as exc:  # malformed input (any shape), unreadable files, missing pandas: exit 2
        print(f"error: {exc}", file=sys.stderr)  # malformed input is exit 2, never "findings"
        return 2


if __name__ == "__main__":
    sys.exit(main())
