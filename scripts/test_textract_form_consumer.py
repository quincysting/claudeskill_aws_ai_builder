"""Tests for textract_form_consumer.py on synthetic Textract blocks, fake clients, the CLI as a subprocess, and
the S3 -> SQS -> handler -> DynamoDB path in moto (Textract stays a fake: moto has no AnalyzeDocument). No PII.
Run: python -m pytest -q scripts/test_textract_form_consumer.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import textract_form_consumer as tfc  # noqa: E402


def _form(fields: list[tuple]) -> list[dict]:
    """fields: (key, value_or_SELECTED/NOT_SELECTED, kv_confidence, page[, word_confidence]) -> Textract-like blocks."""
    blocks = [{"Id": "page1", "BlockType": "PAGE", "Page": 1}]  # real responses start with PAGE/LINE blocks
    for n, (key, value, conf, page, *wconf) in enumerate(fields):
        kid, vid, kw, vw = (f"b{4 * n + i}" for i in range(4))
        word_conf = wconf[0] if wconf else conf
        if value in ("SELECTED", "NOT_SELECTED"):
            vchild = {"Id": vw, "BlockType": "SELECTION_ELEMENT", "SelectionStatus": value, "Confidence": word_conf}
        else:
            vchild = {"Id": vw, "BlockType": "WORD", "Text": value, "Confidence": word_conf}
        blocks += [
            {"Id": kid, "BlockType": "KEY_VALUE_SET", "EntityTypes": ["KEY"], "Confidence": conf, "Page": page,
             "Relationships": [{"Type": "VALUE", "Ids": [vid]}, {"Type": "CHILD", "Ids": [kw]}]},
            {"Id": vid, "BlockType": "KEY_VALUE_SET", "EntityTypes": ["VALUE"], "Confidence": conf, "Page": page,
             "Relationships": [{"Type": "CHILD", "Ids": [vw]}] if value else []},
            {"Id": kw, "BlockType": "WORD", "Text": key, "Confidence": 99.0},
            vchild,
        ]
    return blocks


GOOD = [("First Name:", "Ann", 99, 1), ("Last Name:", "Lee", 98, 1), ("Date of Birth:", "02/14/1990", 97, 1),
        ("E-mail:", "ann@example.com", 96, 1), ("Phone:", "(555) 123-4567", 95, 1),
        ("Credit cards", "SELECTED", 99, 1), ("Cash", "NOT_SELECTED", 99, 1), ("Business", "SELECTED", 99, 1)]


def _sqs(msg_id: str, body) -> dict:
    return {"messageId": msg_id, "body": json.dumps(body)}


def _s3_event(key: str, name: str = "ObjectCreated:Put", etag: str = "abc", version: str | None = None) -> dict:
    obj = {"key": key, "eTag": etag, **({"versionId": version} if version else {})}
    return {"Records": [{"eventName": name, "eventTime": "2026-11-26T11:11:39.000Z",
                         "s3": {"bucket": {"name": "ingest"}, "object": obj}}]}


class AwsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeTextract:
    def __init__(self, blocks: list[dict]):
        self.blocks, self.calls = blocks, []

    def analyze_document(self, Document, FeatureTypes):  # noqa: N803 (boto3 names)
        self.calls.append(Document["S3Object"])
        name = Document["S3Object"]["Name"]
        if "throttled" in name:
            raise AwsError("ProvisionedThroughputExceededException")
        if "multipage" in name:
            raise AwsError("UnsupportedDocumentException")
        return {"Blocks": self.blocks}


class FakeDynamo:
    def __init__(self, deny: bool = False, stale: bool = False):
        self.items, self.puts, self.deny, self.stale = {}, [], deny, stale   # stale: eventually consistent reads

    @staticmethod
    def _k(key: dict) -> str:
        return json.dumps(key, sort_keys=True)

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeNames,  # noqa: N803
              ExpressionAttributeValues, Limit, ProjectionExpression, ConsistentRead=False):
        assert (KeyConditionExpression, ExpressionAttributeNames, ProjectionExpression, Limit) == \
            ("#i = :id", {"#i": "id"}, "#i", 1)
        if self.stale and not ConsistentRead:
            return {"Items": []}                       # the write a moment ago isn't visible yet
        rid = ExpressionAttributeValues[":id"]["S"]
        return {"Items": [{"id": i["id"]} for i in self.items.values() if i["id"]["S"] == rid][:1]}

    def put_item(self, TableName, Item, ConditionExpression):  # noqa: N803
        if self.deny:
            raise AwsError("AccessDeniedException")
        self.puts.append((TableName, Item, ConditionExpression))
        key = {k: v for k, v in Item.items() if k in ("id", "date_time")}
        if self._k(key) in self.items:
            raise AwsError("ConditionalCheckFailedException")
        self.items[self._k(key)] = Item


@contextlib.contextmanager
def _env(**values):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update({k: v for k, v in values.items() if v is not None})
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_s3_objects_shapes():
    test_event = {"Service": "Amazon S3", "Event": "s3:TestEvent"}
    assert tfc.s3_objects(_sqs("m", test_event)) == []
    assert tfc.s3_objects(_sqs("m", {"Type": "Notification", "Message": json.dumps(test_event)})) == []
    objs = tfc.s3_objects(_sqs("m", _s3_event("loan+forms/Jane%27s+form.jpg")))
    assert [(o["key"], o["event_time"]) for o in objs] == [("loan forms/Jane's form.jpg", "2026-11-26T11:11:39.000Z")]
    assert tfc.s3_objects(_sqs("m", _s3_event("a.pdf", name="ObjectRemoved:Delete"))) == []
    assert tfc.s3_objects(_sqs("m", _s3_event("forms/"))) == []  # folder placeholder
    sns = {"Type": "Notification", "Message": json.dumps(_s3_event("b.pdf"))}
    assert [o["key"] for o in tfc.s3_objects(_sqs("m", sns))] == ["b.pdf"]
    for junk in ({"hello": "world"}, ["not", "a", "dict"]):
        try:
            tfc.s3_objects(_sqs("m", junk))
            raise AssertionError("unknown body must raise so it is dead-lettered")
        except ValueError:
            pass


def test_extract_and_build_record_good_form():
    record, issues = tfc.build_record(tfc.extract_pairs(_form(GOOD)))
    assert record["first_name"] == "Ann" and record["email"] == "ann@example.com"
    assert record["options"] == ["Credit cards", "Business"]  # every ticked box, not just the first
    assert issues == []


def test_validation_and_word_level_low_confidence():
    bad = [("First Name:", "Ann", 99, 1), ("Date of Birth:", "02/30/1990", 99, 1),
           ("Email", "ann at example", 99, 1), ("Phone", "555-12", 95, 1, 40), ("", "SELECTED", 99, 1)]
    record, issues = tfc.build_record(tfc.extract_pairs(_form(bad)), min_confidence=80)
    # phone's KV set is 95 but its handwritten word is 40 -> flagged; empty checkbox label is dropped
    assert set(issues) == {"low_confidence:phone:40", "missing:last_name", "invalid:date_of_birth",
                           "invalid:email", "invalid:phone"}, issues
    assert record["options"] == []


def test_multipage_fill_and_conflict():
    pages = [("First Name:", "", 99, 1), ("Signature:", "x", 99, 1), ("First Name:", "Bo", 99, 2),
             ("Last Name:", "Kim", 99, 2), ("Last Name:", "Kim", 99, 3), ("DOB", "1990-01-31", 99, 3)]
    record, issues = tfc.build_record(tfc.extract_pairs(_form(pages)))
    assert (record["first_name"], record["last_name"], record["date_of_birth"]) == ("Bo", "Kim", "1990-01-31")
    assert issues == []  # empty page-1 value filled from page 2; identical repeat is fine
    co_applicant = pages + [("First Name:", "Cy", 99, 4)]
    record, issues = tfc.build_record(tfc.extract_pairs(_form(co_applicant)))
    assert record["first_name"] == "Bo" and issues == ["conflict:first_name"]


def test_handler_partial_batch_idempotency_and_terminal_errors():
    tx, db = FakeTextract(_form(GOOD)), FakeDynamo()
    event = {"Records": [
        _sqs("m-test", {"Service": "Amazon S3", "Event": "s3:TestEvent"}),
        _sqs("m-ok", _s3_event("form+1.jpg")),
        _sqs("m-dup", _s3_event("form+1.jpg")),          # redelivery of the same object version
        _sqs("m-throttled", _s3_event("throttled.pdf")),  # transient -> retry
        _sqs("m-multi", _s3_event("multipage.pdf")),      # terminal -> stub + ack
        _sqs("m-junk", {"not": "s3"}),
    ]}
    with _env(TABLE_NAME="loans", PARTIAL_BATCH_RESPONSE="true", SORT_KEY=None):
        out = tfc.lambda_handler(event, textract=tx, dynamodb=db)
    assert out == {"batchItemFailures": [{"itemIdentifier": "m-throttled"}, {"itemIdentifier": "m-junk"}]}
    # decoded key; TestEvent and the duplicate never reached Textract (Query short-circuit)
    assert [c["Name"] for c in tx.calls] == ["form 1.jpg", "throttled.pdf", "multipage.pdf"]
    assert all(cond == "attribute_not_exists(id)" for _, _, cond in db.puts)
    items = {i["source"]["S"]: i for i in db.items.values()}
    assert set(items) == {"s3://ingest/form 1.jpg", "s3://ingest/multipage.pdf"}
    good = items["s3://ingest/form 1.jpg"]
    assert good["needs_review"] == {"BOOL": False} and good["option"] == {"S": "Credit cards, Business"}
    stub = items["s3://ingest/multipage.pdf"]
    assert stub["needs_review"] == {"BOOL": True}
    assert stub["issues"]["L"][0] == {"S": "unprocessable:UnsupportedDocumentException"}


def test_handler_raises_without_partial_batch_and_on_access_denied():
    event = {"Records": [_sqs("m1", _s3_event("a.jpg")), _sqs("m2", _s3_event("b.jpg"))]}
    with _env(TABLE_NAME="loans", PARTIAL_BATCH_RESPONSE=None, SORT_KEY=None):
        try:  # AccessDenied on put is not a duplicate: must fail; default mode fails the whole invocation
            tfc.lambda_handler(event, textract=FakeTextract(_form(GOOD)), dynamodb=FakeDynamo(deny=True))
            raise AssertionError("expected the invocation to raise")
        except RuntimeError as exc:
            assert "2 message(s) failed" in str(exc)
        ok = tfc.lambda_handler(event, textract=FakeTextract(_form(GOOD)), dynamodb=FakeDynamo())
    assert ok == {"batchItemFailures": []}


def test_pk_sk_schema_sort_key_and_version_id():
    tx, db = FakeTextract(_form(GOOD)), FakeDynamo()
    reupload = _s3_event("v.jpg", version="v1")
    reupload["Records"][0]["eventTime"] = "2026-11-27T09:00:00.000Z"  # same version, new event -> new SK value
    event = {"Records": [_sqs("m1", _s3_event("v.jpg", version="v1")), _sqs("m2", _s3_event("v.jpg", version="v1")),
                         _sqs("m3", reupload), _sqs("m4", _s3_event("v.jpg", version="v2"))]}
    with _env(TABLE_NAME="loan_application", PARTIAL_BATCH_RESPONSE="true", SORT_KEY="date_time"):
        assert tfc.lambda_handler(event, textract=tx, dynamodb=db) == {"batchItemFailures": []}
    assert [c.get("Version") for c in tx.calls] == ["v1", "v2"]  # redelivery and re-upload of v1 skipped
    assert len(db.items) == 2
    assert sorted(i["date_time"]["S"] for i in db.items.values()) == ["v1:abc", "v2:abc"]
    with _env(TABLE_NAME="t", SORT_KEY="first_name"):
        try:
            tfc.lambda_handler({"Records": []}, textract=tx, dynamodb=db)
            raise AssertionError("a SORT_KEY that overwrites a data attribute must be rejected")
        except ValueError:
            pass


def test_two_deliveries_of_one_version_write_once_even_with_eventual_reads():
    first, second = _s3_event("v.jpg", version="v1"), _s3_event("v.jpg", version="v1")
    second["Records"][0]["eventTime"] = "2026-11-26T11:12:00.000Z"   # same version, another eventTime
    tx, db = FakeTextract(_form(GOOD)), FakeDynamo(stale=True)
    with _env(TABLE_NAME="t", PARTIAL_BATCH_RESPONSE="true", SORT_KEY="date_time"):
        for msg in (_sqs("m1", first), _sqs("m2", second)):
            assert tfc.lambda_handler({"Records": [msg]}, textract=tx, dynamodb=db) == {"batchItemFailures": []}
    assert len(db.items) == 1 and len(tx.calls) == 1                 # ConsistentRead finds the first write


def test_sns_wrapper_with_non_json_message_fails_the_message():
    body = {"Type": "Notification", "Message": "plain text alert"}
    with _env(TABLE_NAME="t", PARTIAL_BATCH_RESPONSE="true", SORT_KEY=None):
        out = tfc.lambda_handler({"Records": [_sqs("m-sns", body)]},
                                 textract=FakeTextract([]), dynamodb=FakeDynamo())
    assert out == {"batchItemFailures": [{"itemIdentifier": "m-sns"}]}


def test_error_code_is_read_defensively():
    assert tfc._error_code(AwsError("BadDocumentException")) == "BadDocumentException"
    odd = RuntimeError("x")
    odd.response = None                                              # not a ClientError shape
    assert tfc._error_code(odd) == "" and tfc._error_code(ValueError("y")) == ""


def test_record_id_changes_with_object_version():
    a = {"bucket": "b", "key": "k.jpg", "version_id": None, "etag": "e1"}
    assert tfc.record_id(a) == tfc.record_id(dict(a))
    assert tfc.record_id(a) != tfc.record_id({**a, "etag": "e2"})
    assert tfc.record_id({**a, "version_id": "v1"}) != tfc.record_id({**a, "version_id": "v2"})
    suspended = {**a, "version_id": "null"}                          # versioning suspended: every overwrite is "null"
    assert tfc.record_id(suspended) != tfc.record_id({**suspended, "etag": "e2"})


def _run_cli(*argv: str) -> tuple[int, list[dict], str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = tfc.main(list(argv))
    text, docs, dec, i = out.getvalue(), [], json.JSONDecoder(), 0
    while (i := text.find("{", i)) != -1:
        doc, i = dec.raw_decode(text, i)
        docs.append(doc)
    return rc, docs, err.getvalue()


def test_cli_masking_and_exit_codes():
    with tempfile.TemporaryDirectory() as d:
        good, partial, junk = Path(d, "good.json"), Path(d, "partial.json"), Path(d, "junk.json")
        good.write_text(json.dumps({"Blocks": _form(GOOD)}), encoding="utf-8")
        partial.write_text(json.dumps({"Blocks": _form(GOOD[:1])}), encoding="utf-8")
        junk.write_text(json.dumps(["no", "blocks"]), encoding="utf-8")
        rc, docs, _ = _run_cli("extract", str(good))
        assert rc == 0 and docs[0]["record"]["email"] == "<set>" and "ann@example.com" not in json.dumps(docs)
        assert docs[0]["record"]["options"] == ["Credit cards", "Business"]
        rc, docs, _ = _run_cli("--show-values", "extract", str(good))
        assert rc == 0 and docs[0]["record"]["email"] == "ann@example.com"
        rc, docs, _ = _run_cli("extract", str(partial))
        assert rc == 1 and docs[0]["needs_review"] is True
        assert _run_cli("extract", str(junk))[0] == 2
        malformed = Path(d, "malformed.json")
        malformed.write_text(json.dumps({"Blocks": [{"BlockType": "KEY_VALUE_SET"}]}), encoding="utf-8")
        assert _run_cli("extract", str(malformed))[0] == 2           # no Id: error, not "needs review"
        bom = Path(d, "bom.json")
        bom.write_text(json.dumps({"Blocks": _form(GOOD)}), encoding="utf-8-sig")
        assert _run_cli("extract", str(bom))[0] == 0
        assert _run_cli("extract", str(Path(d, "missing.json")))[0] == 2
        for bad_args in (["analyze", "--s3", "bucket-without-scheme"], ["analyze", "--file", str(Path(d, "no.jpg"))],
                         ["analyze", "--file", str(good)], ["--min-confidence", "120", "extract", str(good)]):
            try:  # argparse errors: exit 2 before any AWS call
                _run_cli(*bad_args)
                raise AssertionError(f"expected SystemExit for {bad_args}")
            except SystemExit as exc:
                assert exc.code == 2, bad_args


# ---------------------------------------------------------------- end to end: the CLI as a subprocess

SCRIPT = Path(__file__).resolve().with_name("textract_form_consumer.py")
FIX = SCRIPT.parent / "fixtures" / "textract_form_consumer"


def _cli(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def test_cli_end_to_end_complete_incomplete_and_bad_input():
    ok = _cli("extract", FIX / "complete_form.json")
    assert ok.returncode == 0 and '"needs_review": false' in ok.stdout and '"email": "<set>"' in ok.stdout, ok.stderr
    assert "ann@example.com" not in ok.stdout
    assert "ann@example.com" in _cli("--show-values", "extract", FIX / "complete_form.json").stdout
    review = _cli("extract", FIX / "incomplete_form.json")
    assert review.returncode == 1 and '"missing:last_name"' in review.stdout
    assert '"low_confidence:phone:60"' in review.stdout
    bad = _cli("extract", FIX / "not_a_response.json")
    assert (bad.returncode, bad.stdout) == (2, "") and "no Blocks list" in bad.stderr
    assert _cli("analyze", "--s3", "not-an-s3-uri").returncode == 2


# ---------------------------------------------------------------- end to end: S3 -> SQS -> handler -> DynamoDB in moto

def _drain(sqs, url):
    out = []
    while batch := sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", []):
        out += batch
    return out


def test_pipeline_end_to_end_against_moto(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1", "TABLE_NAME": "applications", "PARTIAL_BATCH_RESPONSE": "true"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("SORT_KEY", raising=False)
    blocks = json.loads((FIX / "complete_form.json").read_text(encoding="utf-8"))["Blocks"]
    with mock_aws():
        s3, sqs, ddb = (boto3.client(n, region_name="us-east-1") for n in ("s3", "sqs", "dynamodb"))
        s3.create_bucket(Bucket="example-bucket")
        url = sqs.create_queue(QueueName="forms")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        s3.put_bucket_notification_configuration(Bucket="example-bucket", NotificationConfiguration={
            "QueueConfigurations": [{"QueueArn": arn, "Events": ["s3:ObjectCreated:*"]}]})
        s3.put_object(Bucket="example-bucket", Key="forms/my form.jpg", Body=b"image bytes")
        for table, keys in (("applications", [("id", "HASH")]),
                            ("applications_sk", [("id", "HASH"), ("date_time", "RANGE")])):
            ddb.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                             KeySchema=[{"AttributeName": a, "KeyType": t} for a, t in keys],
                             AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys])
        msgs = _drain(sqs, url)
        assert any(json.loads(x["Body"]).get("Event") == "s3:TestEvent" for x in msgs)   # sent on configuration
        event = {"Records": [{"messageId": x["MessageId"], "body": x["Body"]} for x in msgs]}
        textract = FakeTextract(blocks)                                    # moto has no AnalyzeDocument

        assert tfc.lambda_handler(event, textract=textract, dynamodb=ddb) == {"batchItemFailures": []}
        assert [c["Name"] for c in textract.calls] == ["forms/my form.jpg"]
        items = ddb.scan(TableName="applications")["Items"]
        assert len(items) == 1 and items[0]["source"] == {"S": "s3://example-bucket/forms/my form.jpg"}
        assert items[0]["needs_review"] == {"BOOL": False} and items[0]["option"] == {"S": "Credit cards, Business"}
        # redelivery of the same messages: the Query finds the id, so no second OCR call and no second item
        assert tfc.lambda_handler(event, textract=textract, dynamodb=ddb) == {"batchItemFailures": []}
        assert len(textract.calls) == 1 and ddb.scan(TableName="applications")["Count"] == 1

        monkeypatch.setenv("TABLE_NAME", "applications_sk")
        monkeypatch.setenv("SORT_KEY", "date_time")
        for _ in range(2):
            assert tfc.lambda_handler(event, textract=textract, dynamodb=ddb) == {"batchItemFailures": []}
        sk_items = ddb.scan(TableName="applications_sk")["Items"]
        record = next(r for x in msgs for r in json.loads(x["Body"]).get("Records", []))
        obj = record["s3"]["object"]
        assert [i["date_time"]["S"] for i in sk_items] == [f"{obj.get('versionId') or '-'}:{obj['eTag']}"]


if __name__ == "__main__":
    tests = [f for n, f in sorted(globals().items()) if n.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
