#!/usr/bin/env python3
"""Flatten Amazon Textract AnalyzeExpense output into receipt rows and line-item rows, and check them.
It replaces the usual "one AnalyzeExpense call per image in a Spark UDF" flattening, which loses data
without an error. What it keeps that such a UDF drops:
- a line item without a PRICE field is still a row with an empty price;
- a missing TOTAL is empty, not the string '0', which reads as a real zero-value receipt;
- every ExpenseDocument in a response is read (one image can hold several receipts), not only the first;
- an unparseable amount ("FREE", "N/A") becomes an empty value and a finding instead of an exception that
  fails the whole job;
- a receipt with no line items keeps its receipt row (Spark's explode() drops it).

- `parse_expense(resp, source, min_confidence)`: one response -> (receipts, items, findings).
- `parse_money(text)`: one amount per field ('$1,234.56', '(5.00)', '1.234,56', '5.00 CR'); None for
  '2 x 1.50', '10-12', 'TAX 20%' or dates. A '.' followed by exactly 3 digits is a decimal point (US).
- Checks: missing total or vendor, unparseable amounts, line items against SUBTOTAL (or TOTAL), SUBTOTAL +
  TAX against TOTAL, low-confidence money fields. SERVICE_CHARGE, GRATUITY and SHIPPING_HANDLING_CHARGE are
  added and DISCOUNT subtracted before comparing with TOTAL; several TAX amounts (one per rate) are summed.
- `analyze_s3(uris, region, session, save_raw)`: live mode. Lists images under each prefix (read-only for S3)
  and calls textract:AnalyzeExpense with adaptive retries; a failing image is yielded, not raised.
- `write_rows`: CSV (UTF-8 with a BOM, text cells starting with = + - @ escaped against formula injection)
  or JSONL, chosen by extension.

    python textract_expense_rows.py --response r1.json r2.json --items items.csv --receipts receipts.jsonl
    python textract_expense_rows.py --s3 s3://example-bucket/img/ --save-raw raw/ --items items.csv

Live mode bills Textract per page, and the sync API reads one page, so a multipage PDF fails for that file.
Exit codes: 0 nothing at or above --fail-on (default WARN), 1 findings at or above it, 2 any input that
couldn't be read or analyzed, or whose --save-raw copy couldn't be written (the other inputs are still
processed and written). Python 3.10+, standard
library; live mode needs boto3. Test: python -m pytest -q scripts/test_textract_expense_rows.py
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation

SEVERITIES = ("INFO", "WARN", "HIGH")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".pdf", ".tif", ".tiff")
CHARGE_TYPES = ("SERVICE_CHARGE", "GRATUITY", "SHIPPING_HANDLING_CHARGE")   # added on top of SUBTOTAL + TAX
SUMMARY_TYPES = ("VENDOR_NAME", "TOTAL", "SUBTOTAL", "TAX", "INVOICE_RECEIPT_DATE", "INVOICE_RECEIPT_ID",
                 "AMOUNT_DUE", "AMOUNT_PAID", "DISCOUNT") + CHARGE_TYPES
MONEY_TYPES = {"TOTAL", "SUBTOTAL", "TAX", "AMOUNT_DUE", "AMOUNT_PAID", "DISCOUNT", *CHARGE_TYPES}
ITEM_TYPES = {"ITEM": "description", "PRICE": "price", "QUANTITY": "quantity", "UNIT_PRICE": "unit_price"}
MONEY_FIELDS = ("total", "subtotal", "tax")
RECEIPT_COLUMNS = ("source", "doc", "vendor_name", "total", "subtotal", "tax", "other_charges", "receipt_date",
                   "receipt_id", "items")
ITEM_COLUMNS = ("source", "doc", "line", "vendor_name", "total", "description", "price", "quantity", "unit_price")
CENT = Decimal("0.01")
SAVE_ERROR = "_raw_save_error"   # set by analyze_s3 on a response whose --save-raw copy couldn't be written


@dataclass(frozen=True)
class Finding:
    severity: str
    check: str
    where: str
    message: str


NUMBER_RE = re.compile(r"\d{1,3}(?:[  ]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d[\d.,]*\d|\d")  # space only as thousands sep


def parse_money(text: str | None) -> Decimal | None:
    """One amount per field: '$1,234.56' -> 1234.56; '(5.00)', '5.00-', '$-5.00', '−5', '5.00 CR' -> negative;
    '12,50 EUR' / '0,5' -> decimal comma; '1 234,56' -> 1234.56.
    None for no number, more than one number ('2 x 1.50', '10-12') or a percentage ('TAX 20%').
    Convention: ',' + exactly 3 digits is a thousands separator, '.' + 3 digits is a decimal point (US receipts)."""
    if not text or "%" in text:
        return None
    s = text.strip()
    numbers = NUMBER_RE.findall(s)
    if len(numbers) != 1:
        return None
    before, after = s.split(numbers[0], 1)
    negative = bool(re.search(r"[-−]\s*[^\w\s]?\s*$", before) or re.match(r"\s*[-−]", after)
                    or ("(" in before and ")" in after) or re.match(r"\s*CR\b", after, re.I))
    d = re.sub(r"[\s ]", "", numbers[0])
    if "," in d and "." in d:                  # the later separator is the decimal point
        dec, thou = (".", ",") if d.rfind(".") > d.rfind(",") else (",", ".")
        whole, frac = d.rsplit(dec, 1)
        if dec in whole or not _grouped(whole, thou):
            return None
        d = whole.replace(thou, "") + "." + frac
    elif "," in d:                             # '12,50' / '0,5' decimal comma; '1,234' / '1,234,567' thousands
        if d.count(",") == 1 and re.search(r",\d{1,2}$", d):
            d = d.replace(",", ".")
        elif _grouped(d, ","):
            d = d.replace(",", "")
        else:
            return None                        # '1,234,56'
    elif d.count(".") > 1:                     # '1.234.567' thousands dots; '12.05.2024' is a date
        if not _grouped(d, "."):
            return None
        d = d.replace(".", "")
    try:
        value = Decimal(d)
    except InvalidOperation:
        return None
    return -value if negative else value


def _grouped(number: str, sep: str) -> bool:
    """True for thousands grouping like '1,234,567': 1-3 leading digits, then groups of exactly 3."""
    parts = number.split(sep)
    return 1 <= len(parts[0]) <= 3 and all(len(p) == 3 for p in parts[1:])


def _text(field: dict) -> tuple[str, str, float]:
    kind = ((field.get("Type") or {}).get("Text") or "").upper()
    value = field.get("ValueDetection") or {}
    return kind, (value.get("Text") or "").strip(), float(value.get("Confidence") or 0.0)


def _pick(candidates: list, money: bool) -> tuple[str, float]:
    """Best (text, conf): for money fields a parseable value beats a more confident unparseable one."""
    return max(candidates, key=lambda c: ((parse_money(c[0]) is not None) if money else True, c[1]))


def parse_expense(resp: object, source: str = "", min_confidence: float = 80.0):
    """Returns (receipts, items, findings) for one AnalyzeExpense response."""
    if not isinstance(resp, dict) or not isinstance(resp.get("ExpenseDocuments"), list):
        raise ValueError(f"{source or 'response'}: not an AnalyzeExpense response (no ExpenseDocuments list)")
    receipts, items, findings = [], [], []
    if not resp["ExpenseDocuments"]:
        findings.append(Finding("WARN", "receipt.none_found", source, "no expense document detected in the image"))
    for d, doc in enumerate(resp["ExpenseDocuments"], 1):
        where = f"{source}#{d}" if len(resp["ExpenseDocuments"]) > 1 else source
        seen: dict[str, list] = {}
        for field in doc.get("SummaryFields") or []:
            kind, text, conf = _text(field)
            if kind in SUMMARY_TYPES and text:
                seen.setdefault(kind, []).append((text, conf))
        best = {k: _pick(v, k in MONEY_TYPES) for k, v in seen.items()}
        receipt = {"source": source, "doc": d, "vendor_name": best.get("VENDOR_NAME", ("", 0))[0] or None,
                   "receipt_date": best.get("INVOICE_RECEIPT_DATE", ("", 0))[0] or None,
                   "receipt_id": best.get("INVOICE_RECEIPT_ID", ("", 0))[0] or None}
        if "TOTAL" not in best:                # Textract also labels the total AMOUNT_DUE / AMOUNT_PAID
            for alt in ("AMOUNT_DUE", "AMOUNT_PAID"):
                if alt in best:
                    best["TOTAL"] = best[alt]
                    findings.append(Finding("INFO", "receipt.total_fallback", where, f"no TOTAL; used {alt}"))
                    break
        for key, kind in zip(MONEY_FIELDS, ("TOTAL", "SUBTOTAL", "TAX")):
            text, conf = best.get(kind, ("", 0.0))
            receipt[key] = parse_money(text)
            if text and receipt[key] is None:
                findings.append(Finding("WARN", "money.unparseable", where, f"{kind} {text!r} is not an amount"))
            elif text and conf < min_confidence:
                findings.append(Finding("INFO", "money.low_confidence", where, f"{kind} {text!r} at {conf:.0f}%"))
        taxes = sorted({v for v in (parse_money(t) for t, _ in seen.get("TAX", [])) if v is not None})
        if len(taxes) > 1:                     # one TAX field per rate (e.g. GST + PST): use their sum
            receipt["tax"] = sum(taxes)
            findings.append(Finding("INFO", "tax.multiple", where,
                                    f"{len(taxes)} distinct TAX amounts {[str(t) for t in taxes]}: summed"))
        charges = []
        for kind in (*CHARGE_TYPES, "DISCOUNT"):
            if kind not in best:
                continue
            value = parse_money(best[kind][0])
            if value is None:
                findings.append(Finding("WARN", "money.unparseable", where, f"{kind} {best[kind][0]!r} is not an amount"))
            else:   # a discount lowers the total whether Textract read it as '5.00' or '-5.00'
                charges.append(-abs(value) if kind == "DISCOUNT" else value)
        receipt["other_charges"] = sum(charges) if charges else None
        if receipt["total"] is None:
            findings.append(Finding("WARN", "receipt.no_total", where, "no usable TOTAL: stored empty, not 0"))
        if not receipt["vendor_name"]:
            findings.append(Finding("INFO", "receipt.no_vendor", where, "no VENDOR_NAME detected"))
        doc_items = []
        for group in doc.get("LineItemGroups") or []:
            for item in group.get("LineItems") or []:
                doc_items.append(_item_row(item, receipt, len(doc_items) + 1, where, min_confidence, findings))
        if not doc_items:
            findings.append(Finding("INFO", "receipt.no_items", where, "no line items detected; receipt row only"))
        receipt["items"] = len(doc_items)
        receipts.append(receipt)
        items += doc_items
        findings += _reconcile(receipt, [r["price"] for r in doc_items], where)
    return receipts, items, findings


def _item_row(item: dict, receipt: dict, line: int, where: str, min_confidence: float, findings: list) -> dict:
    row = {"source": receipt["source"], "doc": receipt["doc"], "line": line, "vendor_name": receipt["vendor_name"],
           "total": receipt["total"], "description": None, "price": None, "quantity": None, "unit_price": None}
    raw_price = ""
    for field in item.get("LineItemExpenseFields") or []:
        kind, text, conf = _text(field)
        column = ITEM_TYPES.get(kind)
        if not column or not text:
            continue
        row[column] = text if column == "description" else parse_money(text)
        if column == "price":
            raw_price = text
            if row["price"] is not None and conf < min_confidence:
                findings.append(Finding("INFO", "money.low_confidence", f"{where} line {line}",
                                        f"PRICE {text!r} at {conf:.0f}%"))
    if row["price"] is None and row["quantity"] is not None and row["unit_price"] is not None:
        row["price"] = row["quantity"] * row["unit_price"]
        findings.append(Finding("INFO", "item.price_derived", f"{where} line {line}",
                                f"{row['description'] or 'item'}: price = QUANTITY x UNIT_PRICE = {row['price']}"))
    elif row["price"] is None:
        detail = f"price {raw_price!r} is not an amount" if raw_price else "no PRICE field"
        findings.append(Finding("WARN", "item.no_price", f"{where} line {line}",
                                f"{row['description'] or 'item'}: {detail}; row kept with empty price"))
    return row


def _reconcile(receipt: dict, prices: list, where: str) -> list[Finding]:
    out = []
    known = [p for p in prices if p is not None]
    sub, tax, total = receipt["subtotal"], receipt["tax"], receipt["total"]
    # ponytail: charges and discounts are applied after SUBTOTAL; a receipt that discounts before it is flagged
    extra = receipt.get("other_charges") or Decimal(0)
    note = f" + other charges {extra}" if extra else ""
    if known and len(known) == len(prices):          # only reconcile when every line has a price
        items = sum(known)
        if sub is not None and abs(items - sub) > CENT:
            out.append(Finding("WARN", "reconcile.items", where, f"line items sum to {items} but SUBTOTAL is {sub}"))
        elif sub is None and total is not None and tax is not None and abs(items + tax + extra - total) > CENT:
            out.append(Finding("WARN", "reconcile.items", where,
                               f"line items {items} + TAX {tax}{note} != TOTAL {total}"))
        elif sub is None and tax is None and total is not None and abs(items + extra - total) > CENT:
            out.append(Finding("INFO", "reconcile.items", where,          # tax/tip/discount not detected
                               f"line items sum to {items}{note}, TOTAL is {total}; no SUBTOTAL or TAX detected "
                               "to explain the difference"))
    if sub is not None and tax is not None and total is not None and abs(sub + tax + extra - total) > CENT:
        out.append(Finding("WARN", "reconcile.total", where, f"SUBTOTAL {sub} + TAX {tax}{note} != TOTAL {total}"))
    elif sub is not None and tax is None and total is not None and abs(sub + extra - total) > CENT:
        out.append(Finding("INFO", "reconcile.total", where,
                           f"SUBTOTAL {sub}{note} != TOTAL {total} and no TAX detected to explain it"))
    return out


# ---------------------------------------------------------------- live mode
def _split_s3(uri: str) -> tuple[str, str]:
    m = re.fullmatch(r"s3://([^/]+)/?(.*)", uri)
    if not m:
        raise ValueError(f"not an s3:// URI: {uri}")
    return m.group(1), m.group(2)


def _raw_name(bucket: str, key: str) -> str:
    """Collision-free, filesystem-safe name: sanitized bucket+key plus a short hash of the full URI."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{bucket}__{key}")[:150]
    return f"{safe}-{hashlib.sha1(f'{bucket}/{key}'.encode()).hexdigest()[:8]}.json"


def analyze_s3(uris: list[str], region: str | None = None, session=None, save_raw: str | None = None):
    """Yields (source, response-or-exception) for every image under the given prefixes. A per-image Textract error
    (unsupported or oversize document, throttling after retries) is yielded, not raised, so one image cannot abort
    the batch. Listing errors still raise. Read-only for S3; Textract is billed."""
    if session is None:
        import boto3                             # only needed in live mode
        session = boto3.Session(region_name=region)
    from botocore.config import Config
    s3 = session.client("s3", region_name=region)
    textract = session.client("textract", region_name=region,
                              config=Config(retries={"mode": "adaptive", "max_attempts": 10}))  # throttling backoff
    for uri in uris:
        bucket, prefix = _split_s3(uri)
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents") or []:
                key = obj["Key"]
                if not key.lower().endswith(IMAGE_EXT):
                    continue
                try:
                    resp = textract.analyze_expense(Document={"S3Object": {"Bucket": bucket, "Name": key}})
                except Exception as exc:          # botocore ClientError / ParamValidationError for this image only
                    yield f"s3://{bucket}/{key}", exc
                    continue
                resp.pop("ResponseMetadata", None)
                if save_raw:
                    try:
                        os.makedirs(save_raw, exist_ok=True)
                        with open(os.path.join(save_raw, _raw_name(bucket, key)), "w", encoding="utf-8") as fh:
                            json.dump(resp, fh, indent=1, default=str)
                    except OSError as exc:      # costs this image's raw copy, not the rest of the (billed) batch
                        resp[SAVE_ERROR] = f"{type(exc).__name__}: {exc}"
                yield f"s3://{bucket}/{key}", resp


# ---------------------------------------------------------------- output
def _plain(value):
    return str(value) if isinstance(value, Decimal) else value


def _cell(value):
    """CSV: neutralize spreadsheet formulas in text cells (OCR text is untrusted); numbers stay numbers."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return _plain(value)


def write_rows(path: str, rows: list[dict], columns: tuple) -> None:
    if path.lower().endswith(".jsonl"):
        with open(path, "w", newline="", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps({c: _plain(row.get(c)) for c in columns}, ensure_ascii=False) + "\n")
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:   # BOM so Excel reads UTF-8 correctly
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({c: _cell(row.get(c)) for c in columns} for row in rows)


def main(argv=None, session=None) -> int:
    """CLI entry point. `session` (a boto3.Session or anything with .client()) is for tests; the CLI makes its own."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--response", nargs="+", help="saved AnalyzeExpense JSON files")
    src.add_argument("--s3", nargs="+", help="live: s3://bucket/prefix/ to analyze (Textract is billed per page)")
    ap.add_argument("--region")
    ap.add_argument("--save-raw", help="live mode: directory for raw responses")
    ap.add_argument("--items", help="write line items (.csv or .jsonl)")
    ap.add_argument("--receipts", help="write receipts (.csv or .jsonl)")
    ap.add_argument("--min-confidence", type=float, default=80.0)
    ap.add_argument("--fail-on", choices=SEVERITIES, default="WARN")
    ap.add_argument("--json", action="store_true", help="findings as JSON")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="backslashreplace")
    receipts, items, findings, failed = [], [], [], 0
    try:
        if args.s3:
            pairs = analyze_s3(args.s3, args.region, session=session, save_raw=args.save_raw)
        else:
            def load(path):
                try:
                    with open(path, encoding="utf-8-sig") as fh:
                        return path, json.load(fh)
                except (OSError, ValueError) as exc:
                    return path, exc
            pairs = (load(p) for p in args.response)
        it = iter(pairs)
        while True:                               # one bad input is reported, the rest are still processed
            try:
                source, resp = next(it)
            except StopIteration:
                break
            except Exception as exc:              # S3 listing failed mid-way: keep what was parsed, then stop
                failed += 1
                findings.append(Finding("HIGH", "input.failed", "s3 listing", str(exc)[:300]))
                break
            try:
                if isinstance(resp, Exception):
                    raise resp
                save_error = resp.pop(SAVE_ERROR, None) if isinstance(resp, dict) else None
                r, i, f = parse_expense(resp, source, args.min_confidence)
            except Exception as exc:
                failed += 1
                findings.append(Finding("HIGH", "input.failed", source, str(exc)[:300]))
                continue
            if save_error:                        # rows are kept; the run still exits 2
                failed += 1
                findings.append(Finding("HIGH", "raw.save_failed", source, save_error[:300]))
            receipts += r
            items += i
            findings += f
        if args.items:
            write_rows(args.items, items, ITEM_COLUMNS)
        if args.receipts:
            write_rows(args.receipts, receipts, RECEIPT_COLUMNS)
    except Exception as exc:                     # unreadable input or AWS error: never a silent "clean"
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.severity:<5} {f.check:<22} {f.where}: {f.message}")
        print(f"summary: {len(receipts)} receipts, {len(items)} line items, "
              + ", ".join(f"{sum(f.severity == s for f in findings)} {s}" for s in reversed(SEVERITIES)))
    if failed:
        print(f"error: {failed} input(s) could not be processed (see input.failed)", file=sys.stderr)
        return 2
    threshold = SEVERITIES.index(args.fail_on)
    return 1 if any(SEVERITIES.index(f.severity) >= threshold for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
