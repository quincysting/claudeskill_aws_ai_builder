"""Tests for firehose_ingest.py: unit tests on a fake client, the CLI end to end as a subprocess on fixtures, and
`send` against moto's Firehose and S3 (skipped without moto). Run: python -m pytest -q test_firehose_ingest.py"""

import json
import os
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from firehose_ingest import (
    MAX_BATCH_BYTES, MAX_RECORD_BYTES, DeliveryError, InputError, chunk_records, firehose_prefix, main,
    put_batches, read_jsonl,
)

FIRST_FILE_AT = datetime(2026, 11, 27, 23, 56, 18, tzinfo=timezone.utc)  # example-stream-1-2026-11-27-23-56-18-...
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "firehose_ingest.py")
FIX = os.path.join(HERE, "fixtures", "firehose_ingest")


def codes(findings):
    return {f.code for f in findings}


# ------------------------------------------------------------ prefix

def test_plain_prefix_gets_time_path_and_partition_n_columns():
    result, findings = firehose_prefix("trades/", "error/", FIRST_FILE_AT)
    assert result["prefix"] == "trades/2026/11/27/23/"
    assert result["table_root"] == "trades/"
    assert result["partition_columns"] == ["partition_0", "partition_1", "partition_2", "partition_3"]
    assert result["partition_values"] == ["2026", "11", "27", "23"]
    assert result["error_prefix"] is None
    assert codes(findings) == {"prefix.default_time_path", "prefix.error_prefix_static",
                               "prefix.non_hive_partitions", "prefix.register_partitions"}


def test_hive_style_prefix_and_error_prefix():
    result, findings = firehose_prefix(
        "trades/year=!{timestamp:yyyy}/month=!{timestamp:MM}/day=!{timestamp:dd}/hour=!{timestamp:HH}/",
        "errors/!{firehose:error-output-type}/!{timestamp:yyyy/MM/dd}/", FIRST_FILE_AT)
    assert result["prefix"] == "trades/year=2026/month=11/day=27/hour=23/"
    assert result["error_prefix"] == "errors/processing-failed/2026/11/27/"
    assert result["partition_columns"] == ["year", "month", "day", "hour"]
    assert codes(findings) == {"prefix.register_partitions"}


def test_timestamp_literals_day_of_year_and_keys():
    result, _ = firehose_prefix("p/!{timestamp:'d='yyyy-DDD}/!{partitionKeyFromQuery:ticker}/",
                                "e/!{firehose:error-output-type}", FIRST_FILE_AT, keys={"ticker": "AAA"})
    assert result["prefix"] == "p/d=2026-331/AAA/"
    assert result["partition_columns"] == ["d", "partition_1"]  # mixed: key=value folder keeps its key
    assert result["partition_values"] == ["2026-331", "AAA"]


@pytest.mark.parametrize("prefix,error_prefix,code", [
    ("p/!{timestamp:yyyy}/", None, "prefix.error_prefix_required"),
    ("p/!{timestamp:yyyy}/", "errors/", "prefix.error_type_console"),    # console rule only: a warning
    ("p/!{timestamp:yyyy}", "e/!{firehose:error-output-type}", "prefix.no_trailing_slash"),
    ("t=!{partitionKeyFromQuery:t}", "e/!{firehose:error-output-type}", "prefix.no_trailing_slash"),
    ("p/", "e/!{timestamp:yyyy}/", "prefix.error_type_missing"),
    ("p/!{firehose:error-output-type}/", "e/!{firehose:error-output-type}", "prefix.error_type_in_prefix"),
    ("p/", "e/!{firehose:error-output-type}/!{partitionKeyFromQuery:k}", "prefix.partition_key_in_error_prefix"),
    ("x" * 520, None, "prefix.too_long"),
    ("p/", "e" * 513, "prefix.too_long"),                     # static ErrorOutputPrefix too
    ("trades", "error/", "prefix.no_trailing_slash"),
    ("p/", None, "prefix.no_error_prefix"),
])
def test_prefix_rule_errors(prefix, error_prefix, code):
    _, findings = firehose_prefix(prefix, error_prefix, FIRST_FILE_AT)
    assert code in codes(findings)


@pytest.mark.parametrize("prefix", ["p/!{timestamp:yyyy", "p/!{unknown:x}/", "p/!{timestamp:QQ}/",
                                    "p/!{firehose:nope}/", "p/!{timestamp:'open}/"])
def test_prefix_bad_expressions(prefix):
    with pytest.raises(InputError):
        firehose_prefix(prefix, "e/!{firehose:error-output-type}", FIRST_FILE_AT)


def test_random_string_folder_and_file_name_prefix():
    result, findings = firehose_prefix("p/!{firehose:random-string}/!{timestamp:yyyy}/name-",
                                       "e/!{firehose:error-output-type}", FIRST_FILE_AT)
    assert result["partition_columns"] == ["partition_0", "partition_1"]  # 'name-' is a file-name prefix
    assert "prefix.random_partition" in codes(findings)


def test_table_root_override_and_mismatch():
    result, _ = firehose_prefix("lake/trades/", "e/", FIRST_FILE_AT, table_root="lake")
    assert result["table_root"] == "lake/" and result["partition_columns"][0] == "partition_0"
    assert result["partition_values"][0] == "trades"
    _, findings = firehose_prefix("lake/trades/", "e/", FIRST_FILE_AT, table_root="other/")
    assert "prefix.table_root_mismatch" in codes(findings)
    # the location string svv_external_tables shows
    result, findings = firehose_prefix("trades/", "error/", FIRST_FILE_AT,
                                       table_root="s3://example-bucket/trades/")
    assert result["table_root"] == "trades/" and len(result["partition_columns"]) == 4
    assert "prefix.table_root_mismatch" not in codes(findings)


def test_static_error_prefix_with_expression_prefix_is_only_a_warning(capsys):
    assert main(["prefix", "--prefix", "p/!{timestamp:yyyy}/", "--error-prefix", "errors/"]) == 0
    assert "WARN prefix.error_type_console" in capsys.readouterr().err


def test_times_are_utc_naive_or_aware():
    sydney = datetime(2026, 11, 28, 10, 56, 18, tzinfo=timezone(timedelta(hours=11)))
    naive = datetime(2026, 11, 27, 23, 56, 18)  # treated as UTC, same as the CLI
    for when in (sydney, naive, FIRST_FILE_AT):
        assert firehose_prefix("p/", "e/", when)[0]["prefix"] == "p/2026/11/27/23/"


def test_dynamic_partitioning_prefix_gets_no_time_path():
    result, findings = firehose_prefix("ticker=!{partitionKeyFromQuery:ticker}/",
                                       "e/!{firehose:error-output-type}/", FIRST_FILE_AT, keys={"ticker": "AAA"})
    assert result["prefix"] == "ticker=AAA/" and result["partition_columns"] == ["ticker"]
    assert "prefix.dynamic_no_time_path" in codes(findings)



# -------------------------------------------------------------- send

class AwsError(Exception):
    """Stands in for botocore ClientError: carries .response['Error']['Code']."""

    delivery_stats: dict  # attached by put_batches on non-retryable errors
    undelivered_indices: list

    def __init__(self, code):
        super().__init__(f"boom {code}")
        self.response = {"Error": {"Code": code}}


class FakeFirehose:
    """Rejects listed payloads (`times` attempts each, -1 = forever), raises queued error codes,
    or answers with a fixed `entries` list."""

    def __init__(self, reject=None, raise_codes=(), entries=None):
        self.reject = dict(reject or {})
        self.raise_codes = list(raise_codes)
        self.entries = entries
        self.calls = []

    def put_record_batch(self, DeliveryStreamName, Records):
        assert DeliveryStreamName
        self.calls.append([r["Data"] for r in Records])
        if self.raise_codes:
            raise AwsError(self.raise_codes.pop(0))
        if self.entries is not None:
            return {"RequestResponses": self.entries}
        out = []
        for r in Records:
            left = self.reject.get(r["Data"], 0)
            if left:
                self.reject[r["Data"]] = left - 1
                out.append({"ErrorCode": "ServiceUnavailableException", "ErrorMessage": "slow down"})
            else:
                out.append({"RecordId": "id"})
        return {"FailedPutCount": sum("ErrorCode" in e for e in out), "RequestResponses": out}


def no_sleep(_):
    pass


def test_only_rejected_records_are_resent():
    records = [f'{{"n": {i}}}'.encode() for i in range(1200)]
    fake = FakeFirehose(reject={records[3]: 1, records[700]: 1})
    stats = put_batches(fake, "example-stream", records, sleep=no_sleep)
    assert stats == {"records": 1200, "batches": 3, "calls": 5, "resent": 2, "delivered": 1200}
    assert [len(c) for c in fake.calls] == [500, 1, 500, 1, 200]
    assert fake.calls[1] == [records[3]] and fake.calls[3] == [records[700]]


def test_permanent_rejection_reports_exact_indices_after_all_batches():
    records = [f'{{"n": {i}}}'.encode() for i in range(1500)]
    fake = FakeFirehose(reject={records[3]: -1, records[1499]: -1})
    with pytest.raises(DeliveryError) as exc:
        put_batches(fake, "s", records, max_attempts=3, sleep=no_sleep)
    err = exc.value
    assert err.failed_indices == [3, 1499] and err.failed == 2
    assert err.codes == {"ServiceUnavailableException": 2}
    assert err.stats["delivered"] == 1498 and err.stats["batches"] == 3   # later batches were still sent
    assert "2 of 1500" in str(err)


@pytest.mark.parametrize("code", ["ServiceUnavailableException", "ThrottlingException", "InternalFailure"])
def test_retryable_exceptions_are_retried(code):
    fake = FakeFirehose(raise_codes=[code])
    delays = []
    stats = put_batches(fake, "s", [b"x"], sleep=delays.append, rand=lambda: 1.0)
    assert stats["calls"] == 2 and delays == [0.4]


def test_non_retryable_error_keeps_every_undelivered_index():
    records = [f'{{"n": {i}}}'.encode() for i in range(1200)]

    class FailsOnSecondBatch(FakeFirehose):
        def put_record_batch(self, DeliveryStreamName, Records):
            if len(self.calls) >= 4:  # batch 1: 1 call + 3 retries, then batch 2 fails hard
                self.calls.append([])
                raise AwsError("AccessDeniedException")
            return super().put_record_batch(DeliveryStreamName, Records)

    fake = FailsOnSecondBatch(reject={records[3]: -1, records[7]: -1})
    with pytest.raises(AwsError) as exc:
        put_batches(fake, "s", records, max_attempts=4, sleep=no_sleep)
    left = exc.value.undelivered_indices
    assert left[:2] == [3, 7] and left[2:] == list(range(500, 1200))
    assert exc.value.delivery_stats["delivered"] == 498


def test_missing_record_id_counts_as_failure_and_length_mismatch():
    with pytest.raises(DeliveryError):
        put_batches(FakeFirehose(entries=[{}]), "s", [b"x"], max_attempts=1)
    with pytest.raises(RuntimeError, match="RequestResponses"):
        put_batches(FakeFirehose(entries=[]), "s", [b"x"])


def test_length_mismatch_reports_only_the_unconfirmed_records():
    records = [f'{{"n": {i}}}'.encode() for i in range(501)]

    class ShortSecondBatch(FakeFirehose):
        def put_record_batch(self, DeliveryStreamName, Records):
            if self.calls:                                    # batch 1 (500) is fine, batch 2 answers short
                self.calls.append([r["Data"] for r in Records])
                return {"RequestResponses": []}
            return super().put_record_batch(DeliveryStreamName, Records)

    with pytest.raises(RuntimeError, match="RequestResponses") as exc:
        put_batches(ShortSecondBatch(), "s", records, sleep=no_sleep)
    assert exc.value.undelivered_indices == [500] and exc.value.delivery_stats["delivered"] == 500


def test_chunking_limits_and_validation():
    big = b"x" * (MAX_RECORD_BYTES // 2)
    batches = chunk_records([big] * 10)
    assert all(sum(map(len, b)) <= MAX_BATCH_BYTES for b in batches) and sum(map(len, batches)) == 10
    for bad in ([b""], [b"x" * (MAX_RECORD_BYTES + 1)], ["text"]):
        with pytest.raises(InputError):
            chunk_records(bad)
    with pytest.raises(InputError):
        put_batches(FakeFirehose(), "bad name!", [b"x"])
    with pytest.raises(InputError):
        put_batches(FakeFirehose(), "s", [b"x"], max_attempts=0)


def test_read_jsonl_tolerates_bom(tmp_path):
    data = tmp_path / "bom.jsonl"
    data.write_bytes('﻿{"ticker": "AAA"}\n\n{"ticker": "BBB"}\n'.encode("utf-8"))
    assert read_jsonl(str(data), newline=True) == ([b'{"ticker": "AAA"}\n', b'{"ticker": "BBB"}\n'], [1, 3])


# --------------------------------------------------------------- cli

def test_cli_prefix_and_send_dry_run(tmp_path, capsys):
    assert main(["prefix", "--prefix", "trades/", "--at", "2026-11-27T23:56:18Z"]) == 0
    assert json.loads(capsys.readouterr().out)["prefix"] == "trades/2026/11/27/23/"
    assert main(["prefix", "--prefix", "p/", "--at", "2026-11-27T23:56:18"]) == 0   # naive = UTC
    assert json.loads(capsys.readouterr().out)["prefix"] == "p/2026/11/27/23/"
    assert main(["prefix", "--prefix", "p/!{timestamp:yyyy}/"]) == 1
    assert main(["prefix", "--prefix", "p/", "--at", "yesterday"]) == 2
    assert main(["prefix", "--prefix", "p/", "--key", "novalue"]) == 2
    capsys.readouterr()
    data = tmp_path / "records.jsonl"
    data.write_text('{"ticker": "AAA"}\n\n{"ticker": "BBB"}\n', encoding="utf-8")
    assert main(["send", "--stream", "example-stream", "--file", str(data), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {"records": 2, "batches": 1}
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"ok": 1}\nnot json\n', encoding="utf-8")
    assert main(["send", "--stream", "example-stream", "--file", str(bad), "--dry-run"]) == 2
    assert main(["send", "--stream", "example-stream", "--file", str(tmp_path / "missing.jsonl"), "--dry-run"]) == 2
    latin = tmp_path / "latin.jsonl"
    latin.write_bytes(b'{"name": "\xe9"}\n')                      # Latin-1, not UTF-8
    assert main(["send", "--stream", "example-stream", "--file", str(latin), "--dry-run"]) == 2


@pytest.mark.parametrize("fake,rc,marker", [
    (FakeFirehose(raise_codes=["AccessDeniedException"]), 2, "ERROR aws: AwsError"),
    (FakeFirehose(entries=[{"ErrorCode": "InternalFailure"}] * 2), 1, "ERROR delivery: 2 of 2"),
])
def test_cli_send_errors_exit_codes(tmp_path, capsys, monkeypatch, fake, rc, marker):
    data = tmp_path / "records.jsonl"
    data.write_text('{"a": 1}\n\n{"a": 2}\n', encoding="utf-8")
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: fake))
    monkeypatch.setattr("firehose_ingest.time.sleep", no_sleep)
    assert main(["send", "--stream", "example-stream", "--file", str(data)]) == rc
    captured = capsys.readouterr()
    assert captured.out == "" and marker in captured.err
    assert json.loads(captured.err.strip().splitlines()[-1])["undelivered_lines"] == [1, 3]  # file line numbers


def test_cli_send_with_injected_client(tmp_path, capsys):
    data = tmp_path / "records.jsonl"
    data.write_text('{"a": 1}\n{"a": 2}\n', encoding="utf-8")
    assert main(["send", "--stream", "example-stream", "--file", str(data)], client=FakeFirehose()) == 0
    assert json.loads(capsys.readouterr().out)["delivered"] == 2


# ---------------------------------------------------------------- end to end: the CLI as a subprocess, and moto

def _cli(*args):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=env, capture_output=True, text=True,
                          timeout=60)


def test_e2e_prefix_pass_fail_and_bad_input():
    ok = _cli("prefix", "--prefix", "orders/year=!{timestamp:yyyy}/month=!{timestamp:MM}/",
              "--error-prefix", "errors/!{firehose:error-output-type}/", "--at", "2026-01-31T23:56:18Z",
              "--table-root", "s3://example-bucket/orders/")
    assert ok.returncode == 0
    result = json.loads(ok.stdout)
    assert result["prefix"] == "orders/year=2026/month=01/" and result["partition_columns"] == ["year", "month"]
    assert "WARN prefix.register_partitions" in ok.stderr
    fail = _cli("prefix", "--prefix", "orders/!{timestamp:yyyy}/")       # expressions but no ErrorOutputPrefix
    assert fail.returncode == 1 and fail.stdout == "" and "ERROR prefix.error_prefix_required" in fail.stderr
    bad = _cli("prefix", "--prefix", "orders/!{nope:x}/", "--error-prefix", "e/!{firehose:error-output-type}/")
    assert bad.returncode == 2 and "ERROR input" in bad.stderr


def test_e2e_send_dry_run_and_bad_files():
    ok = _cli("send", "--stream", "example-stream", "--file", os.path.join(FIX, "records.jsonl"), "--dry-run")
    assert ok.returncode == 0 and json.loads(ok.stdout) == {"records": 2, "batches": 1}
    bad = _cli("send", "--stream", "example-stream", "--file", os.path.join(FIX, "records_bad_line.jsonl"),
               "--dry-run")
    assert bad.returncode == 2 and "records_bad_line.jsonl:2 is not JSON" in bad.stderr
    assert _cli("send", "--stream", "bad name!", "--file", os.path.join(FIX, "records.jsonl")).returncode == 2


def test_e2e_send_against_moto_lands_under_the_predicted_prefix(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(name, value)
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="example-bucket")
        boto3.client("firehose").create_delivery_stream(
            DeliveryStreamName="example-stream", DeliveryStreamType="DirectPut",
            ExtendedS3DestinationConfiguration={"RoleARN": "arn:aws:iam::111122223333:role/firehose",
                                                "BucketARN": "arn:aws:s3:::example-bucket", "Prefix": "orders/"})
        before = datetime.now(timezone.utc)
        assert main(["send", "--stream", "example-stream", "--file", os.path.join(FIX, "records.jsonl"),
                     "--newline", "--region", "us-east-1"]) == 0
        after = datetime.now(timezone.utc)
        keys = [o["Key"] for o in s3.list_objects_v2(Bucket="example-bucket").get("Contents", [])]
        assert len(keys) == 1
        expected = {firehose_prefix("orders/", "errors/", t)[0]["prefix"] for t in (before, after)}
        assert any(keys[0].startswith(p) for p in expected), (keys, expected)
        body = s3.get_object(Bucket="example-bucket", Key=keys[0])["Body"].read().decode()
        assert [json.loads(line)["order_id"] for line in body.splitlines()] == ["o-1", "o-2"]
        assert main(["send", "--stream", "no-such-stream", "--file", os.path.join(FIX, "records.jsonl"),
                     "--region", "us-east-1"]) == 2                          # a failed AWS call


def test_e2e_stream_prefix_matches_the_glue_table_in_moto(monkeypatch, capsys):
    """A Parquet-converting stream and its Glue table in moto: the stream's stored Prefix must land under the
    table's location, with folders that become the table's partition keys. moto stores the conversion config
    but doesn't evaluate prefix expressions or write Parquet, so object keys aren't checked here."""
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(name, value)
    with mock_aws():
        glue = boto3.client("glue")
        glue.create_database(DatabaseInput={"Name": "lake_db"})
        glue.create_table(DatabaseName="lake_db", TableInput={
            "Name": "orders", "PartitionKeys": [{"Name": "year", "Type": "string"}, {"Name": "month", "Type": "string"}],
            "StorageDescriptor": {"Location": "s3://example-bucket/orders/",
                                  "Columns": [{"Name": "order_id", "Type": "string"},
                                              {"Name": "price", "Type": "decimal(18,2)"}]}})
        boto3.client("s3").create_bucket(Bucket="example-bucket")
        firehose = boto3.client("firehose")
        firehose.create_delivery_stream(
            DeliveryStreamName="example-stream", DeliveryStreamType="DirectPut",
            ExtendedS3DestinationConfiguration={
                "RoleARN": "arn:aws:iam::111122223333:role/firehose", "BucketARN": "arn:aws:s3:::example-bucket",
                "Prefix": "orders/year=!{timestamp:yyyy}/month=!{timestamp:MM}/",
                "ErrorOutputPrefix": "errors/!{firehose:error-output-type}/",
                "BufferingHints": {"SizeInMBs": 128, "IntervalInSeconds": 300}, "CompressionFormat": "UNCOMPRESSED",
                "DataFormatConversionConfiguration": {
                    "Enabled": True, "InputFormatConfiguration": {"Deserializer": {"OpenXJsonSerDe": {}}},
                    "OutputFormatConfiguration": {"Serializer": {"ParquetSerDe": {}}},
                    "SchemaConfiguration": {"RoleARN": "arn:aws:iam::111122223333:role/firehose",
                                            "DatabaseName": "lake_db", "TableName": "orders", "VersionId": "LATEST"}}})
        dest = firehose.describe_delivery_stream(DeliveryStreamName="example-stream")[
            "DeliveryStreamDescription"]["Destinations"][0]["ExtendedS3DestinationDescription"]
        table = glue.get_table(DatabaseName=dest["DataFormatConversionConfiguration"]["SchemaConfiguration"][
            "DatabaseName"], Name="orders")["Table"]
        capsys.readouterr()
        assert main(["prefix", "--prefix", dest["Prefix"], "--error-prefix", dest["ErrorOutputPrefix"],
                     "--table-root", table["StorageDescriptor"]["Location"], "--at", "2026-01-31T23:00:00Z"]) == 0
        out = capsys.readouterr()
        assert "prefix.table_root_mismatch" not in out.err
        assert json.loads(out.out)["partition_columns"] == [k["Name"] for k in table["PartitionKeys"]]
        assert main(["send", "--stream", "example-stream", "--file", os.path.join(FIX, "records.jsonl"),
                     "--newline", "--region", "us-east-1"]) == 0
