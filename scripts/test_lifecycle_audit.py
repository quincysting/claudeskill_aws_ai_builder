"""Tests for lifecycle_audit.py: fakes, the CLI as a subprocess on fixture files, and --bucket mode against moto's
S3. AWS is never called. Run: python -m pytest -q test_lifecycle_audit.py"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import lifecycle_audit as la

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "lifecycle_audit.py"
FIX = HERE / "fixtures" / "lifecycle_audit"

# A landing bucket and an archive bucket, as the S3 console writes them.
LANDING = {"Rules": [{"ID": "delete_after_7_days", "Status": "Enabled", "Filter": {}, "Expiration": {"Days": 7}}]}
ARCHIVE = {"Rules": [{"ID": "move_after_30_days", "Status": "Enabled", "Filter": {},
                      "Transitions": [{"Days": 30, "StorageClass": "STANDARD_IA"},
                                      {"Days": 365, "StorageClass": "GLACIER_IR"}]}]}


def msgs(findings, level):
    return " | ".join(m for lv, m in findings if lv == level)


def cfg(*rules):
    return {"Rules": list(rules)}


def test_lab_configs():
    f = la.audit(ARCHIVE, min_retention_days=2555)
    assert msgs(f, "ERROR") == "" and "AbortIncompleteMultipartUpload" in msgs(f, "WARN")
    assert "no whole-bucket expiration" in msgs(la.audit(ARCHIVE, max_retention_days=2555), "WARN")
    f = la.audit(LANDING, landing=True)
    assert msgs(f, "ERROR") == "" and "ETL processed" in msgs(f, "WARN")
    assert "below the 2555-day retention" in msgs(la.audit(LANDING, min_retention_days=2555), "ERROR")


@pytest.mark.parametrize("trans,text", [
    ([("GLACIER_IR", 60), ("STANDARD_IA", 90)], "breaks the waterfall"),
    ([("STANDARD_IA", 30), ("GLACIER", 30)], "breaks the waterfall"),
    ([("GLACIER_IR", 4), ("DEEP_ARCHIVE", 20)], "90-day minimum duration"),
    ([("ONEZONE_IA", 30), ("GLACIER_IR", 120)], "breaks the waterfall"),
])
def test_transition_errors(trans, text):
    assert text in msgs(la.audit(cfg(la.rule("r", trans))), "ERROR")


def test_transition_boundaries():
    assert la.audit(cfg(la.rule("ok", [("GLACIER_IR", 4), ("DEEP_ARCHIVE", 94)]))) == []  # the docs' example
    early = la.audit(cfg(la.rule("e", [("STANDARD_IA", 7)])))
    assert msgs(early, "ERROR") == "" and "day 7" in msgs(early, "WARN")
    nc = {"ID": "nc", "Status": "Enabled", "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
          "NoncurrentVersionTransitions": [{"NoncurrentDays": 60, "StorageClass": "GLACIER_IR"},
                                           {"NoncurrentDays": 90, "StorageClass": "STANDARD_IA"}]}
    assert "nc (noncurrent)" in msgs(la.audit(cfg(nc)), "ERROR")
    assert "unknown StorageClass" in msgs(la.audit(cfg(la.rule("u", [("STANDARD_IA", 30)]) | {
        "Transitions": [{"Days": 30, "StorageClass": "REDUCED_REDUNDANCY"}]})), "ERROR")


def test_date_based_rules_are_warnings():
    dated = {"ID": "d", "Status": "Enabled", "Filter": {}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
             "Transitions": [{"Date": "2030-01-01T00:00:00Z", "StorageClass": "GLACIER"}],
             "Expiration": {"Date": "2035-01-01T00:00:00Z"}}
    f = la.audit(cfg(dated), max_retention_days=2555)
    assert msgs(f, "ERROR") == "" and "not audited" in msgs(f, "WARN") and "after the date" in msgs(f, "WARN")
    assert "no whole-bucket expiration" not in msgs(f, "WARN")             # everything expires from the date
    f = la.audit(cfg(dated), min_retention_days=2555)
    assert "can't keep the 2555-day retention" in msgs(f, "ERROR")
    mixed = dict(dated, Transitions=[{"Date": "2030-01-01T00:00:00Z", "StorageClass": "GLACIER"},
                                     {"Days": 400, "StorageClass": "DEEP_ARCHIVE"}])
    f = la.audit(cfg(mixed))
    assert msgs(f, "ERROR") == "" and "mixes Date- and Days-based" in msgs(f, "WARN")


def test_expiration_and_retention():
    assert "not after its last transition" in msgs(la.audit(cfg(la.rule("x", [("STANDARD_IA", 30)],
                                                                         expire_days=30))), "ERROR")
    f = la.audit(cfg(la.rule("x", [("GLACIER_IR", 30)], expire_days=60)))
    assert msgs(f, "ERROR") == "" and "90-day minimum" in msgs(f, "WARN")
    scoped = la.audit(cfg(la.rule("tmp", expire_days=7, prefix="tmp/")), min_retention_days=2555)
    assert msgs(scoped, "ERROR") == ""                                   # a prefix-scoped expiry isn't the data
    assert "beyond the 2555-day maximum" in msgs(la.audit(cfg(la.rule("l", expire_days=10_000)),
                                                          max_retention_days=2555), "WARN")
    clash = cfg(la.rule("t", [("STANDARD_IA", 30)]), la.rule("e", expire_days=20))
    assert "before t transitions" in msgs(la.audit(clash), "WARN")
    small_exp = la.rule("s", expire_days=5) | {"Filter": {"ObjectSizeLessThan": 1000}}
    big_ia = la.rule("b", [("STANDARD_IA", 30)]) | {"Filter": {"ObjectSizeGreaterThan": 1000}}
    f = la.audit(cfg(small_exp, big_ia), landing=True)
    assert "before b transitions" not in msgs(f, "WARN") and msgs(f, "ERROR") == "" and "ETL" not in msgs(f, "WARN")
    f = la.audit(cfg(small_exp, big_ia), min_retention_days=100)
    assert "every object its size filter matches at day 5, below the 100-day retention" in msgs(f, "ERROR")
    assert la.audit({"Rules": []}) == [("ERROR", "no lifecycle rules: nothing transitions or expires")]


def test_rule_shape_errors():
    off = la.rule("off", [("STANDARD_IA", 30)]) | {"Status": "Disabled"}
    assert "Disabled" in msgs(la.audit(cfg(off)), "WARN")
    assert "no action" in msgs(la.audit(cfg({"ID": "a", "Status": "Enabled", "Filter": {}})), "ERROR")
    assert "no action" in msgs(la.audit(cfg({"ID": "e", "Status": "Enabled", "Expiration": {}})), "ERROR")
    assert "duplicate rule ID" in msgs(la.audit(cfg(la.rule("a"), la.rule("a"))), "ERROR")
    tag_abort = {"ID": "t", "Status": "Enabled", "Filter": {"Tag": {"Key": "k", "Value": "v"}},
                 "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}
    assert "tag filter" in msgs(la.audit(cfg(tag_abort)), "ERROR")


@pytest.mark.parametrize("bad", [
    {"Rules": ["x"]}, {"Rules": [{"ID": "a"}]}, {"Rules": [{"Status": "Enabled", "Filter": "x"}]},
    {"Rules": [{"Status": "Enabled", "Transitions": [{"Days": "30", "StorageClass": "GLACIER"}]}]},
    {"Rules": [{"Status": "Enabled", "Expiration": {"Days": True}}]}, ["not", "a", "dict"],
    {"Rules": [{"Status": "Enabled", "Filter": {"And": "x"}, "Expiration": {"Days": 1}}]},
    {"Rules": [{"ID": None, "Status": "Enabled", "Expiration": {"Days": 1}}]},
    {"Rules": [{"Status": "Enabled", "Filter": {"Prefix": 5}, "Expiration": {"Days": 1}}]},
    {"Rules": [{"Status": "Enabled", "Prefix": 5, "Expiration": {"Days": 1}}]},
    {"Rules": [{"Status": "Enabled", "Filter": {"Tag": "x"}, "Expiration": {"Days": 1}}]},
])
def test_malformed_input_raises(bad):
    with pytest.raises(ValueError):
        la.audit(bad)


def test_landing_scope_small_objects_and_versioning():
    assert "ETL" not in msgs(la.audit(cfg(la.rule("p", expire_days=7, prefix="processed/")), landing=True), "WARN")
    tagged = {"ID": "t", "Status": "Enabled", "Expiration": {"Days": 7}, "Filter": {"Tag": {"Key": "done", "Value": "y"}}}
    assert "ETL" not in msgs(la.audit(cfg(tagged), landing=True), "WARN")
    legacy = {"ID": "lg", "Status": "Enabled", "Prefix": "", "Expiration": {"Days": 7}}
    assert "ETL processed" in msgs(la.audit(cfg(legacy), landing=True), "WARN")
    objs = [("data/a", 50_000), ("data/b", 200_000), ("logs/c", 10)]
    assert "1 of 2 listed objects" in msgs(la.audit(cfg(la.rule("d", [("STANDARD_IA", 30)], prefix="data/")),
                                                    objects=objs), "WARN")
    sized = la.rule("s", [("STANDARD_IA", 30)]) | {"Filter": {"And": {"Prefix": "", "ObjectSizeGreaterThan": 0}}}
    assert "128 KB" not in msgs(la.audit(cfg(sized), objects=objs), "WARN")
    glacier = {"TransitionDefaultMinimumObjectSize": "varies_by_storage_class",
               "Rules": [la.rule("g", [("GLACIER", 0)])]}
    assert "128 KB" not in msgs(la.audit(glacier, objects=objs), "WARN")
    assert "delete marker" in msgs(la.audit(cfg(sized), versioned=True), "WARN")


class NoLifecycle(Exception):
    response = {"Error": {"Code": "NoSuchLifecycleConfiguration"}}


class FakeS3:
    def __init__(self, config=None, status="Enabled", pages=(), error=None):
        self.config, self.status, self.pages, self.error = config, status, pages, error

    def get_bucket_lifecycle_configuration(self, Bucket):
        if self.error:
            raise self.error
        if self.config is None:
            raise NoLifecycle()
        return self.config

    def get_bucket_versioning(self, Bucket):
        return {"Status": self.status} if self.status else {}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        pages = self.pages

        class Paginator:
            def paginate(self, Bucket):
                return iter(pages)
        return Paginator()


def test_bucket_mode_with_a_fake_client(capsys):
    pages = [{"Contents": [{"Key": "a", "Size": 10}, {"Key": "b", "Size": 500_000}]}, {}]
    assert la.main(["audit", "--bucket", "example-bucket"], s3=FakeS3(ARCHIVE, pages=pages)) == 0
    out = capsys.readouterr().out
    assert "1 of 2 listed objects" in out and "noncurrent" in out       # versioning on, no noncurrent rule
    cfg_, versioned, objs = la.read_bucket("example-bucket", 1, FakeS3(ARCHIVE, status="Suspended", pages=pages))
    assert versioned and objs == [("a", 10)]
    assert la.main(["audit", "--bucket", "example-bucket"], s3=FakeS3(None)) == 1   # no rules at all
    assert la.main(["audit", "--bucket", "example-bucket"], s3=FakeS3(error=RuntimeError("AccessDenied"))) == 2


def test_cli(tmp_path):
    def write(name, data):
        path = tmp_path / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)
    good = write("good.json", cfg(la.rule("g", [("STANDARD_IA", 30), ("GLACIER_IR", 365)])))
    bad = write("bad.json", cfg(la.rule("b", [("GLACIER_IR", 60), ("STANDARD_IA", 90)])))
    assert la.main(["audit", "--config", good]) == 0
    assert la.main(["audit", "--config", bad]) == 1
    for path in (write("junk.json", "not json"), write("m.json", {"Rules": [{"Status": "Enabled", "Filter": "x"}]}),
                 write("deep.json", "[" * 100_000 + "]" * 100_000), str(tmp_path / "missing.json")):
        assert la.main(["audit", "--config", path]) == 2
    assert la.main(["build", "--id", "a", "--transition", "STANDARD_IA:30", "--transition", "GLACIER_IR:365"]) == 0
    assert la.main(["build", "--id", "a", "--transition", "GLACIER_IR:60", "--transition", "STANDARD_IA:90"]) == 1
    for argv in (["build", "--id", "a", "--expire", "-5"], ["build", "--id", "a", "--transition", "STANDARD_IA:٣٠"]):
        with pytest.raises(SystemExit) as e:
            la.main(argv)
        assert e.value.code == 2


# ---------------------------------------------------------------- retention regressions

def test_size_tag_prefix_and_noncurrent_expirations_against_the_retention():
    sized = {"ID": "z", "Status": "Enabled", "Filter": {"ObjectSizeGreaterThan": 0}, "Expiration": {"Days": 1}}
    assert "every object its size filter matches at day 1" in msgs(la.audit(cfg(sized), min_retention_days=2555),
                                                                     "ERROR")
    tagged = {"ID": "t", "Status": "Enabled", "Filter": {"Tag": {"Key": "class", "Value": "scratch"}},
              "Expiration": {"Days": 30}}
    f = la.audit(cfg(tagged), min_retention_days=2555)
    assert msgs(f, "ERROR") == "" and "deletes objects with its tag at day 30" in msgs(f, "WARN")
    scoped = la.audit(cfg(la.rule("tmp", expire_days=7, prefix="tmp/")), min_retention_days=2555)
    assert msgs(scoped, "ERROR") == "" and "fine only if no records are among them" in msgs(scoped, "WARN")
    nc = la.rule("nc", expire_days=3000) | {"NoncurrentVersionExpiration": {"NoncurrentDays": 30}}
    f = la.audit(cfg(nc), min_retention_days=2555)
    assert msgs(f, "ERROR") == "" and "deletes noncurrent versions 30 days after" in msgs(f, "WARN")
    assert "noncurrent versions" not in msgs(la.audit(cfg(nc)), "WARN")


def test_date_based_expiration_on_a_prefix_is_not_a_whole_bucket_error():
    dated = {"ID": "d", "Status": "Enabled", "Filter": {"Prefix": "exports/"}, "Expiration": {"Date": "2030-01-01T00:00:00Z"}}
    assert msgs(la.audit(cfg(dated), min_retention_days=2555), "ERROR") == ""


# ---------------------------------------------------------------- the CLI as a subprocess

BLOCKED_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
BLOCKED_ENV.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                   AWS_EC2_METADATA_DISABLED="true", PYTHONDONTWRITEBYTECODE="1")


def run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=BLOCKED_ENV, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.parametrize("fixture,extra,code,text", [
    ("archive.json", ["--min-retention-days", "2555", "--max-retention-days", "3650"], 0, "OK: no findings"),
    ("landing.json", ["--landing"], 0, "whether or not the ETL processed them"),
    ("landing.json", ["--min-retention-days", "2555"], 1, "below the 2555-day retention"),
    ("backwards.json", [], 1, "breaks the waterfall order"),
    ("malformed.json", [], 2, "Filter and Filter.And must be objects"),
])
def test_e2e_audit_fixture(fixture, extra, code, text):
    r = run_cli("audit", "--config", str(FIX / fixture), *extra)
    assert r.returncode == code, r.stdout + r.stderr
    assert text in r.stdout + r.stderr


def test_e2e_build_prints_a_config_that_audits_clean(tmp_path):
    r = run_cli("build", "--id", "archive", "--transition", "STANDARD_IA:30", "--transition", "GLACIER_IR:365",
                "--expire", "2600")
    assert r.returncode == 0 and r.stderr == ""
    path = tmp_path / "built.json"
    path.write_text(r.stdout, encoding="utf-8")
    assert run_cli("audit", "--config", str(path), "--min-retention-days", "2555").returncode == 0


def test_e2e_bucket_mode_without_credentials_is_exit_2():
    r = run_cli("audit", "--bucket", "example-bucket")
    assert r.returncode == 2 and r.stderr.startswith("error:")


# ---------------------------------------------------------------- moto

def test_moto_bucket_mode_reads_lifecycle_versioning_and_sizes(monkeypatch, capsys):
    moto = pytest.importorskip("moto")
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        import boto3

        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="example-bucket")
        assert la.main(["audit", "--bucket", "example-bucket"]) == 1            # NoSuchLifecycleConfiguration
        assert "no lifecycle rules" in capsys.readouterr().out
        s3.put_bucket_lifecycle_configuration(Bucket="example-bucket", LifecycleConfiguration=json.loads(
            (FIX / "archive.json").read_text()))
        s3.put_bucket_versioning(Bucket="example-bucket", VersioningConfiguration={"Status": "Enabled"})
        s3.put_object(Bucket="example-bucket", Key="statements/small.csv", Body=b"x" * 100)
        s3.put_object(Bucket="example-bucket", Key="statements/big.parquet", Body=b"x" * 200_000)
        assert la.main(["audit", "--bucket", "example-bucket", "--min-retention-days", "2555"]) == 0
        out = capsys.readouterr().out
        assert "1 of 2 listed objects are under 128 KB" in out and "delete marker" in out
        s3.put_bucket_lifecycle_configuration(Bucket="example-bucket", LifecycleConfiguration=json.loads(
            (FIX / "landing.json").read_text()))
        assert la.main(["audit", "--bucket", "example-bucket", "--min-retention-days", "2555"]) == 1
        assert la.main(["audit", "--bucket", "missing-bucket"]) == 2



def test_s3_shape_rules_for_expiration():
    zero = {"ID": "z", "Status": "Enabled", "Filter": {}, "Expiration": {"Days": 0}}
    assert "must be a non-zero positive integer" in msgs(la.audit(cfg(zero)), "ERROR")
    both = {"ID": "b", "Status": "Enabled", "Filter": {}, "Expiration": {"Days": 30, "ExpiredObjectDeleteMarker": True}}
    assert "can't be combined with Days or Date" in msgs(la.audit(cfg(both)), "ERROR")
    marker = {"ID": "m", "Status": "Enabled", "Filter": {}, "Expiration": {"ExpiredObjectDeleteMarker": True}}
    assert msgs(la.audit(cfg(marker)), "ERROR") == ""


def test_put_bucket_input_is_unwrapped():
    put_input = {"Bucket": "example-bucket", "LifecycleConfiguration": ARCHIVE}
    assert la.audit(put_input) == la.audit(ARCHIVE)
    assert la.audit({"LifecycleConfiguration": {"Rules": []}}) == [("ERROR", "no lifecycle rules: nothing transitions or expires")]


@pytest.mark.parametrize("bad", [{}, {"LifecycleConfiguration": {"Rule": []}}, {"Bucket": "example-bucket"}])
def test_a_config_without_a_rules_list_is_bad_input(bad, tmp_path):
    with pytest.raises(ValueError, match="Rules"):
        la.audit(bad)
    path = tmp_path / "c.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    assert la.main(["audit", "--config", str(path)]) == 2
