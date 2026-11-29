"""Tests for textract_expense_rows.py on synthetic AnalyzeExpense responses, the CLI run as a subprocess on
fixtures/textract_expense_rows/, and live mode listing moto S3 (Textract stays a stub: moto has no AnalyzeExpense).
Run: python -m pytest -q scripts/test_textract_expense_rows.py"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import textract_expense_rows as m  # noqa: E402


def field(kind, text, conf=99.0):
    return {"Type": {"Text": kind, "Confidence": 99.0}, "ValueDetection": {"Text": text, "Confidence": conf}}


def doc(summary=(), items=()):
    return {"SummaryFields": [field(*s) for s in summary],
            "LineItemGroups": [{"LineItems": [{"LineItemExpenseFields": [field(*f) for f in it]} for it in items]}]}


# A synthetic sample receipt: 7 items, SUBTOTAL 51.06, TAX 20% 10.21, TOTAL 61.27.
SAMPLE_ITEMS = [("Lorem ipsum dolor", "$3.99"), ("Dolor sit amet", "$5.99"), ("Lorem ipsum", "$4.50"),
             ("Lorem ipsum dolor", "$19.99"), ("Dolor sit amet", "$7.50"), ("Lorem ipsum", "$0.69"),
             ("Lorem ipsum dolor", "$8.40")]
SAMPLE_RECEIPT = {"ExpenseDocuments": [doc(
    summary=[("VENDOR_NAME", "Company «LOREM»"), ("SUBTOTAL", "$51.06"), ("TAX", "$10.21"),
             ("TOTAL", "$61.27"), ("INVOICE_RECEIPT_ID", "#12345")],
    items=[[("ITEM", d), ("PRICE", p), ("EXPENSE_ROW", f"{d} {p}")] for d, p in SAMPLE_ITEMS])]}


def kinds(findings):
    return {(f.severity, f.check) for f in findings}


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = m.main(argv)
    return code, out.getvalue(), err.getvalue()


def test_sample_receipt_is_clean():
    receipts, items, findings = m.parse_expense(SAMPLE_RECEIPT, "s3://textract-x/img/receipt_0.jpeg")
    assert findings == []
    assert receipts[0]["total"] == Decimal("61.27") and receipts[0]["items"] == 7
    assert [i["price"] for i in items] == [Decimal(p[1:]) for _, p in SAMPLE_ITEMS]
    assert {i["vendor_name"] for i in items} == {"Company «LOREM»"}


def test_money_parsing():
    cases = {"$1,234.56": "1234.56", "(5.00)": "-5.00", "5.00-": "-5.00", "-$2.10": "-2.10", "12,50 EUR": "12.50",
             "1.234,56": "1234.56", "1,234": "1234", "1.234.567": "1234567", "TOTAL 7": "7",
             "$-5.00": "-5.00", "−5.00": "-5.00", "5.00 CR": "-5.00", "0,5": "0.5", "1 234,56": "1234.56",
             "USD 12.00": "12.00", "1.234": "1.234"}                      # '.'+3 digits = decimal (US convention)
    for text, want in cases.items():
        assert m.parse_money(text) == Decimal(want), (text, m.parse_money(text))
    for text in (None, "", "FREE", "N/A", "$", "2 x 1.50", "10-12", "TAX 20%",     # several numbers or a percent
                 "2 1.50", "12.05.2024", "1,234,56"):                               # OCR-joined, date, bad grouping
        assert m.parse_money(text) is None, text
    assert m.parse_money("12 345 678.90") == Decimal("12345678.90")


def test_per_row_udf_gaps_are_handled():
    resp = {"ExpenseDocuments": [
        doc(summary=[("VENDOR_NAME", "Shop A")],                                     # no TOTAL at all
            items=[[("ITEM", "Coffee")],                                              # no PRICE field
                   [("ITEM", "Sample"), ("PRICE", "FREE")],                           # unparseable price
                   [("ITEM", "Tea"), ("PRICE", "$3.00"), ("QUANTITY", "2"), ("UNIT_PRICE", "1.50")]]),
        doc(summary=[("VENDOR_NAME", "Shop B"), ("TOTAL", "$9.00")])]}               # 2nd receipt, no items
    receipts, items, findings = m.parse_expense(resp, "img/two.jpg")
    assert [r["vendor_name"] for r in receipts] == ["Shop A", "Shop B"]               # ExpenseDocuments[1] read
    assert receipts[0]["total"] is None and receipts[1]["items"] == 0                 # None, not '0'; row kept
    assert [(i["description"], i["price"]) for i in items] == [("Coffee", None), ("Sample", None),
                                                                ("Tea", Decimal("3.00"))]
    assert items[2]["quantity"] == Decimal("2") and items[2]["unit_price"] == Decimal("1.50")
    got = kinds(findings)
    assert {("WARN", "receipt.no_total"), ("WARN", "item.no_price")} <= got
    assert sum(f.check == "item.no_price" for f in findings) == 2
    assert any("FREE" in f.message for f in findings)
    assert all(f.where.startswith("img/two.jpg#") for f in findings)                 # doc index in location


def test_reconciliation_and_confidence():
    bad = {"ExpenseDocuments": [doc(
        summary=[("VENDOR_NAME", "V"), ("SUBTOTAL", "10.00"), ("TAX", "1.00"), ("TOTAL", "12.00", 55.0),
                 ("TOTAL", "11.00", 40.0)],                                           # most confident TOTAL wins
        items=[[("ITEM", "a"), ("PRICE", "4.00")], [("ITEM", "b"), ("PRICE", "5.00", 60.0)]])]}
    receipts, _, findings = m.parse_expense(bad, "r.jpg")
    assert receipts[0]["total"] == Decimal("12.00")
    got = kinds(findings)
    assert {("WARN", "reconcile.items"), ("WARN", "reconcile.total"), ("INFO", "money.low_confidence")} <= got
    assert ("INFO", "receipt.no_vendor") not in got
    # A receipt with no SUBTOTAL or TAX field: 3 items = 51.90, TOTAL 56.58, no SUBTOTAL/TAX field -> INFO, not WARN
    green = [[("ITEM", "Coffee"), ("PRICE", "3.00")], [("ITEM", "Lunch"), ("PRICE", "45.90")],
             [("ITEM", "Coke"), ("PRICE", "3.00")]]
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "GREEN FIELD"), ("TOTAL", "56.58")],
                                                        green)]}, "receipt_0.jpeg")
    assert kinds(f) == {("INFO", "reconcile.items")}
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "GREEN FIELD"), ("TAX", "4.68"),
                                                         ("TOTAL", "56.58")], green)]}, "receipt_0.jpeg")
    assert f == []                                                                 # items + TAX = TOTAL
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "G"), ("TAX", "1.00"),
                                                         ("TOTAL", "56.58")], green)]}, "r.jpeg")
    assert kinds(f) == {("WARN", "reconcile.items")}
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "V"), ("SUBTOTAL", "10.00"),
                                                         ("TOTAL", "99.00")], [[("ITEM", "a"), ("PRICE", "10.00")]])]}, "r")
    assert ("INFO", "reconcile.total") in kinds(f)                                 # SUBTOTAL != TOTAL, no TAX
    empty = m.parse_expense({"ExpenseDocuments": []}, "blank.jpg")[2]
    assert kinds(empty) == {("WARN", "receipt.none_found")}
    try:
        m.parse_expense({"Blocks": []}, "analyze_document.json")                   # wrong API's response
        raise AssertionError("accepted a non-AnalyzeExpense response")
    except ValueError:
        pass


def test_review_round_fields():
    # a parseable TOTAL beats a more confident label-only TOTAL
    r, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "V"), ("TOTAL", "Total", 99.0),
                                                         ("TOTAL", "61.27", 90.0)])]}, "r")
    assert r[0]["total"] == Decimal("61.27") and ("WARN", "receipt.no_total") not in kinds(f)
    # one TAX per rate is summed
    r, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "V"), ("SUBTOTAL", "100.00"),
                                                         ("TAX", "5.00"), ("TAX", "7.00"), ("TOTAL", "112.00")],
                                                        [[("ITEM", "x"), ("PRICE", "100.00")]])]}, "r")
    assert r[0]["tax"] == Decimal("12.00") and kinds(f) == {("INFO", "tax.multiple")}
    # AMOUNT_DUE stands in for a missing TOTAL; a receipt without items is reported
    r, _, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "V"), ("AMOUNT_DUE", "$9.00")])]}, "r")
    assert r[0]["total"] == Decimal("9.00")
    assert kinds(f) == {("INFO", "receipt.total_fallback"), ("INFO", "receipt.no_items")}
    # price derived from QUANTITY x UNIT_PRICE
    _, i, f = m.parse_expense({"ExpenseDocuments": [doc([("VENDOR_NAME", "V"), ("TOTAL", "3.00")],
                                                        [[("ITEM", "Tea"), ("QUANTITY", "2"), ("UNIT_PRICE", "1.50")]])]},
                              "r")
    assert i[0]["price"] == Decimal("3.00") and kinds(f) == {("INFO", "item.price_derived")}


def test_cli_files_and_exit_codes():
    with tempfile.TemporaryDirectory() as tmp:
        p = lambda name: os.path.join(tmp, name)  # noqa: E731
        with open(p("sample.json"), "w", encoding="utf-8") as fh:
            json.dump(SAMPLE_RECEIPT, fh)
        code, out, _ = run_cli(["--response", p("sample.json"), "--items", p("items.csv"), "--receipts", p("r.jsonl")])
        assert code == 0 and "1 receipts, 7 line items" in out
        with open(p("items.csv"), encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
        assert lines[0] == ",".join(m.ITEM_COLUMNS) and len(lines) == 8 and lines[1].endswith(",3.99,,")
        with open(p("r.jsonl"), encoding="utf-8") as fh:
            assert json.loads(fh.readline())["total"] == "61.27"
        with open(p("bad.json"), "w", encoding="utf-8") as fh:
            json.dump({"ExpenseDocuments": [doc(summary=[("VENDOR_NAME", "x")])]}, fh)
        code, out, _ = run_cli(["--response", p("bad.json"), "--json"])
        assert code == 1 and {"receipt.no_total"} <= {f["check"] for f in json.loads(out)}
        assert run_cli(["--response", p("bad.json"), "--fail-on", "HIGH"])[0] == 0
        with open(p("junk.json"), "w", encoding="utf-8") as fh:
            fh.write("not json")
        code, out, err = run_cli(["--response", p("junk.json"), p("sample.json"), "--items", p("partial.csv")])
        assert code == 2 and err.startswith("error: 1 input")                       # bad file reported...
        assert "input.failed" in out and "1 receipts, 7 line items" in out          # ...good file still done
        assert os.path.exists(p("partial.csv"))
        inj = {"ExpenseDocuments": [doc([("VENDOR_NAME", "=HYPERLINK(1)"), ("TOTAL", "-1.00")],
                                        [[("ITEM", "=cmd()"), ("PRICE", "-1.00")]])]}
        with open(p("inj.json"), "w", encoding="utf-8") as fh:
            json.dump(inj, fh)
        run_cli(["--response", p("inj.json"), "--items", p("inj.csv")])
        with open(p("inj.csv"), encoding="utf-8-sig") as fh:
            row = fh.read().splitlines()[1]
        assert "'=HYPERLINK(1)" in row and "'=cmd()" in row and ",-1.00," in row    # text escaped, numbers kept

        def listing_fails(*_args, **_kwargs):                                       # S3 listing breaks on page 2
            yield "s3://b/img/receipt_0.jpeg", SAMPLE_RECEIPT
            raise RuntimeError("AccessDenied on ListObjectsV2 page 2")
        real, m.analyze_s3 = m.analyze_s3, listing_fails
        try:
            code, out, _ = run_cli(["--s3", "s3://b/img/", "--items", p("live.csv")])
        finally:
            m.analyze_s3 = real
        assert code == 2 and "input.failed" in out and "s3 listing" in out
        with open(p("live.csv"), encoding="utf-8-sig") as fh:
            assert len(fh.read().splitlines()) == 8                                # page-1 rows still written


def test_charges_and_discounts_explain_the_total():
    # SUBTOTAL 40 + TAX 4 + GRATUITY 6 - DISCOUNT 5 = 45: no finding, whatever sign the discount was read with
    for discount in ("5.00", "-5.00", "(5.00)"):
        r, _, f = m.parse_expense({"ExpenseDocuments": [doc(
            [("VENDOR_NAME", "V"), ("SUBTOTAL", "40.00"), ("TAX", "4.00"), ("GRATUITY", "6.00"),
             ("DISCOUNT", discount), ("TOTAL", "45.00")], [[("ITEM", "a"), ("PRICE", "40.00")]])]}, "r")
        assert f == [] and r[0]["other_charges"] == Decimal("1.00"), (discount, f)
    # without SUBTOTAL: items + TAX + SERVICE_CHARGE = TOTAL
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc(
        [("VENDOR_NAME", "V"), ("TAX", "1.00"), ("SERVICE_CHARGE", "2.00"), ("TOTAL", "13.00")],
        [[("ITEM", "a"), ("PRICE", "10.00")]])]}, "r")
    assert f == []
    # a charge that doesn't close the gap is still a WARN, and an unreadable one is reported
    _, _, f = m.parse_expense({"ExpenseDocuments": [doc(
        [("VENDOR_NAME", "V"), ("SUBTOTAL", "40.00"), ("TAX", "4.00"), ("GRATUITY", "see below"),
         ("TOTAL", "50.00")], [[("ITEM", "a"), ("PRICE", "40.00")]])]}, "r")
    assert {("WARN", "reconcile.total"), ("WARN", "money.unparseable")} <= kinds(f)


class _Paginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, Bucket, Prefix):
        return [{"Contents": [{"Key": k} for k in self.pages.get(Prefix, [])]}]


class _Client:
    def __init__(self, calls):
        self.calls = calls

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _Paginator({"img/": ["img/", "img/receipt_0.jpeg", "img/notes.txt"], "img2/": ["img2/receipt_10.JPEG"],
                           "mixed/": ["mixed/bad.pdf", "mixed/ok.png"]})

    def analyze_expense(self, Document):
        self.calls.append(Document["S3Object"]["Name"])
        if Document["S3Object"]["Name"].endswith("bad.pdf"):
            raise RuntimeError("UnsupportedDocumentException")
        return dict(SAMPLE_RECEIPT, ResponseMetadata={"HTTPStatusCode": 200})


class _Session:
    region_name = "us-east-1"

    def __init__(self):
        self.calls = []

    def client(self, name, region_name=None, config=None):
        if name == "textract":
            assert config is not None and config.retries["mode"] == "adaptive"
        return _Client(self.calls)


def test_live_mode_with_stub_session():
    pytest.importorskip("botocore")                                   # analyze_s3 builds a botocore Config
    session = _Session()
    with tempfile.TemporaryDirectory() as tmp:
        pairs = list(m.analyze_s3(["s3://textract-x/img/", "s3://textract-x/img2/"], session=session, save_raw=tmp))
        assert session.calls == ["img/receipt_0.jpeg", "img2/receipt_10.JPEG"]        # folders and .txt skipped
        assert [s for s, _ in pairs] == ["s3://textract-x/img/receipt_0.jpeg", "s3://textract-x/img2/receipt_10.JPEG"]
        first = pairs[0][1]
        assert isinstance(first, dict) and "ResponseMetadata" not in first
        names = sorted(os.listdir(tmp))
        assert len(names) == 2 and all(n.startswith("textract-x__img") and n.endswith(".json") for n in names)
    with tempfile.TemporaryDirectory() as tmp:            # --save-raw pointing at a file: every write fails
        blocker, out, err = os.path.join(tmp, "not_a_dir"), io.StringIO(), io.StringIO()
        open(blocker, "w").close()
        session = _Session()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = m.main(["--s3", "s3://textract-x/img/", "s3://textract-x/img2/", "--save-raw", blocker,
                           "--items", os.path.join(tmp, "items.csv")], session=session)
        assert code == 2 and session.calls == ["img/receipt_0.jpeg", "img2/receipt_10.JPEG"]   # batch continued
        assert out.getvalue().count("raw.save_failed") == 2 and "s3 listing" not in out.getvalue()
        with open(os.path.join(tmp, "items.csv"), encoding="utf-8-sig") as fh:
            assert len(fh.read().splitlines()) == 15                   # both images' rows kept
    mixed = list(m.analyze_s3(["s3://textract-x/mixed/"], session=_Session()))
    assert isinstance(mixed[0][1], Exception) and isinstance(mixed[1][1], dict)   # one bad image, batch continues
    assert m._raw_name("b", "a/b") != m._raw_name("b", "a__b")                     # no filename collisions
    try:
        list(m.analyze_s3(["textract-x/img/"], session=_Session()))
        raise AssertionError("accepted a non-s3 URI")
    except ValueError:
        pass


# ---------------------------------------------------------------- end to end: the CLI as a subprocess

SCRIPT = Path(__file__).resolve().with_name("textract_expense_rows.py")
FIX = SCRIPT.parent / "fixtures" / "textract_expense_rows"


def _cli(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def test_cli_end_to_end_clean_gaps_and_bad_input(tmp_path):
    ok = _cli("--response", FIX / "balanced_receipt.json", "--items", tmp_path / "items.csv",
              "--receipts", tmp_path / "receipts.jsonl")
    assert ok.returncode == 0 and "summary: 1 receipts, 2 line items, 0 HIGH, 0 WARN, 0 INFO" in ok.stdout, ok.stdout
    items = (tmp_path / "items.csv").read_text(encoding="utf-8-sig").splitlines()
    assert items[0] == ",".join(m.ITEM_COLUMNS) and len(items) == 3
    receipt = json.loads((tmp_path / "receipts.jsonl").read_text(encoding="utf-8"))
    assert (receipt["total"], receipt["other_charges"]) == ("45.00", "1.00")         # gratuity 6, discount 5
    gaps = _cli("--response", FIX / "receipt_with_gaps.json")
    assert gaps.returncode == 1 and "summary: 2 receipts, 3 line items" in gaps.stdout
    assert "receipt.no_total" in gaps.stdout and "Bread: no PRICE field; row kept" in gaps.stdout
    assert _cli("--response", FIX / "receipt_with_gaps.json", "--fail-on", "HIGH").returncode == 0
    bad = _cli("--response", FIX / "not_an_expense_response.json", FIX / "balanced_receipt.json")
    assert bad.returncode == 2 and "input.failed" in bad.stdout and "summary: 1 receipts" in bad.stdout
    assert "error: 1 input(s) could not be processed" in bad.stderr


# ---------------------------------------------------------------- end to end: live mode against moto

def test_live_mode_lists_moto_s3_and_writes_rows(monkeypatch, tmp_path, capsys):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    sample = json.loads((FIX / "balanced_receipt.json").read_text(encoding="utf-8"))

    class StubTextract:                      # moto has no AnalyzeExpense; S3 below is moto's
        def __init__(self):
            self.calls = []

        def analyze_expense(self, Document):  # noqa: N803 (boto3 names)
            self.calls.append(Document["S3Object"]["Name"])
            if Document["S3Object"]["Name"].endswith(".pdf"):
                raise RuntimeError("UnsupportedDocumentException")
            return dict(sample, ResponseMetadata={"HTTPStatusCode": 200})

    with mock_aws():
        real = boto3.Session(region_name="us-east-1")
        s3 = real.client("s3")
        s3.create_bucket(Bucket="example-bucket")
        for key in ("img/", "img/a.jpg", "img/notes.txt", "img/b.PNG", "img2/c.jpeg", "img2/multi.pdf", "other/d.jpg"):
            s3.put_object(Bucket="example-bucket", Key=key, Body=b"x")
        textract = StubTextract()

        class Session:
            def client(self, name, region_name=None, config=None):
                return textract if name == "textract" else real.client(name, region_name=region_name)

        code = m.main(["--s3", "s3://example-bucket/img/", "--items", str(tmp_path / "img.csv"),
                       "--save-raw", str(tmp_path / "raw")], session=Session())
        out = capsys.readouterr().out
        assert code == 0 and "summary: 2 receipts, 4 line items" in out, out
        assert textract.calls == ["img/a.jpg", "img/b.PNG"]                  # folder marker and .txt skipped
        assert len((tmp_path / "img.csv").read_text(encoding="utf-8-sig").splitlines()) == 5
        assert len(os.listdir(tmp_path / "raw")) == 2

        code = m.main(["--s3", "s3://example-bucket/img2/"], session=Session())
        out = capsys.readouterr().out
        assert code == 2 and "input.failed" in out and "summary: 1 receipts" in out   # the PDF fails, c.jpeg is kept
        code = m.main(["--s3", "s3://no-such-bucket/img/"], session=Session())
        assert code == 2 and "s3 listing" in capsys.readouterr().out


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok")
