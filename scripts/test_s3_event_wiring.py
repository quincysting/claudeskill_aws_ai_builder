"""Self-test for s3_event_wiring.py. No AWS needed: fake S3 and Lambda clients.

Run: python -m pytest -q test_s3_event_wiring.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re

import pytest

import s3_event_wiring as w

SPEC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "s3_event_wiring", "pipeline_spec.json")
FN = "arn:aws:lambda:us-east-1:111122223333:function:"

# A bucket's configuration as S3 returns it (capitalised filter names, ResponseMetadata, EventBridge on).
CONFIG = {
    "ResponseMetadata": {"HTTPStatusCode": 200},
    "LambdaFunctionConfigurations": [{
        "Id": "analyse_text",
        "LambdaFunctionArn": FN + "analyse",
        "Events": ["s3:ObjectCreated:Put"],
        "Filter": {"Key": {"FilterRules": [{"Name": "Suffix", "Value": ".txt"}]}},
    }],
    "QueueConfigurations": [{"Id": "audit_queue", "QueueArn": "arn:aws:sqs:us-east-1:111122223333:audit",
                             "Events": ["s3:ObjectRemoved:*"]}],
    "EventBridgeConfiguration": {},
}
CRAWL = w.Rule("start_crawler", FN + "crawl", ("s3:ObjectCreated:Put",), "analysis/", ".json")


def test_parses_all_destination_types_and_capitalised_filters() -> None:
    rules = w.rules_from_config(CONFIG)
    assert [r.id for r in rules] == ["analyse_text", "audit_queue"]
    assert rules[0].suffix == ".txt" and rules[0].prefix == ""
    assert rules[1].events == ("s3:ObjectRemoved:*",)


def test_different_suffixes_do_not_overlap_even_with_overlapping_prefixes() -> None:
    # "" is a prefix of everything, but .txt and .json don't overlap, so S3 accepts both.
    assert not w.conflicts([*w.rules_from_config(CONFIG), CRAWL])


def test_overlap_rules() -> None:
    any_json = w.Rule("any_json", "f", ("s3:ObjectCreated:*",), "", ".json")
    assert w.overlaps(any_json, CRAWL)  # ObjectCreated:* covers Put, "" covers the prefix, same suffix
    assert not w.overlaps(any_json._replace(events=("s3:ObjectRemoved:*",)), CRAWL)
    assert not w.overlaps(CRAWL._replace(id="x", prefix="transcripts/"), CRAWL)  # sibling folders
    assert w.overlaps(CRAWL._replace(id="x", suffix="data.json"), CRAWL)  # ".json" is a suffix of "data.json"
    assert not w.overlaps(CRAWL._replace(id="x", events=("s3:ObjectCreated:Post",)), CRAWL)


def test_notes_flag_put_only_and_unprefixed_rules() -> None:
    found = w.notes(w.rules_from_config(CONFIG))
    assert any("analyse_text: s3:ObjectCreated:Put only" in n for n in found)
    assert any("analyse_text: no prefix" in n for n in found)
    assert not w.notes([w.Rule("ok", "f", ("s3:ObjectCreated:*",), "in/", ".mp3")])


def test_merge_keeps_other_destinations_and_replaces_by_id() -> None:
    merged = w.merge_rule(CONFIG, CRAWL)
    assert "ResponseMetadata" not in merged
    assert merged["QueueConfigurations"] == CONFIG["QueueConfigurations"]
    assert merged["EventBridgeConfiguration"] == {}  # keeps EventBridge delivery on
    assert [c["Id"] for c in merged["LambdaFunctionConfigurations"]] == ["analyse_text", CRAWL.id]
    assert merged["LambdaFunctionConfigurations"][1]["Filter"]["Key"]["FilterRules"] == [
        {"Name": "prefix", "Value": "analysis/"}, {"Name": "suffix", "Value": ".json"}]
    again = w.merge_rule(merged, CRAWL._replace(suffix=".jsonl"))  # same Id: replaced, not duplicated
    assert len(again["LambdaFunctionConfigurations"]) == 2
    assert w.rules_from_config(again)[1].suffix == ".jsonl"
    assert len(CONFIG["LambdaFunctionConfigurations"]) == 1  # input untouched


def test_merge_refuses_ambiguous_rule_and_ids_used_by_other_destinations() -> None:
    with pytest.raises(ValueError, match="analyse_text"):
        w.merge_rule(CONFIG, w.Rule("all_txt", "f", ("s3:ObjectCreated:*",), "", "t.txt"))
    with pytest.raises(ValueError, match="audit_queue"):
        w.merge_rule(CONFIG, CRAWL._replace(id="audit_queue"))


def test_rule_without_filters_round_trips() -> None:
    rule = w.Rule("all", "arn:f", ("s3:ObjectCreated:*",))
    assert "Filter" not in w.rule_to_config(rule)
    assert w.rules_from_config({"LambdaFunctionConfigurations": [w.rule_to_config(rule)]}) == [rule]


def test_trace_pipeline_reaches_the_crawler_without_a_loop() -> None:
    steps, looped = w.trace(*w.load_spec(SPEC), "example-audio-in", "calls/call-0001.mp3")
    assert not looped
    assert [s.strip().split(" -> ")[-1] for s in steps] == ["transcribe", "analyse", "crawl"]
    assert steps[1].startswith("  example-text-out/transcripts/")


def test_trace_flags_self_and_two_function_loops() -> None:
    rules = {"b": [w.Rule("on_json", "enrich", suffix=".json")]}
    steps, looped = w.trace(rules, {"enrich": [("b", "out/enriched.json")]}, "b", "in/x.json")
    assert looped and steps[-1].strip().startswith("LOOP: enrich")
    rules = {"b": [w.Rule("r1", "f1", suffix=".a"), w.Rule("r2", "f2", suffix=".b")]}
    assert w.trace(rules, {"f1": [("b", "x.b")], "f2": [("b", "x.a")]}, "b", "start.a")[1]


def test_trace_other_event_types() -> None:
    rules = {"b": [w.Rule("put_only", "f", ("s3:ObjectCreated:Put",)), w.Rule("mpu", "g", ("s3:ObjectCreated:*",), "big/")]}
    steps, _ = w.trace(rules, {}, "b", "big/x.mp3", "s3:ObjectCreated:CompleteMultipartUpload")
    assert [s.split(" -> ")[-1] for s in steps] == ["g"]  # the Put-only rule misses multipart uploads


class Conflict(Exception):
    pass


class FakeLambda:
    exceptions = type("E", (), {"ResourceConflictException": Conflict})

    def __init__(self) -> None:
        self.statements: dict[str, dict] = {}

    def add_permission(self, **kw: str) -> None:
        if kw["StatementId"] in self.statements:
            raise Conflict
        self.statements[kw["StatementId"]] = kw


def test_allow_s3_invoke_is_idempotent_and_sets_source_account() -> None:
    lam = FakeLambda()
    assert w.allow_s3_invoke(lam, FN + "crawl", "example.bucket") is True
    assert w.allow_s3_invoke(lam, FN + "crawl", "example.bucket") is False
    assert w.allow_s3_invoke(lam, FN + "crawl", "example-bucket", bucket_account="123456789012") is True
    stmts = sorted(lam.statements.values(), key=lambda s: s["SourceArn"])
    assert [s["SourceAccount"] for s in stmts] == ["123456789012", "111122223333"]
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", s["StatementId"]) for s in stmts)


class FakeS3:
    def __init__(self, config: dict, fail: bool = False) -> None:
        self.config, self.fail, self.written = config, fail, None

    def get_bucket_notification_configuration(self, Bucket: str) -> dict:  # noqa: N803 - boto3 names
        if self.fail:
            raise RuntimeError("AccessDenied")
        return json.loads(json.dumps(self.config))

    def put_bucket_notification_configuration(self, Bucket: str, NotificationConfiguration: dict) -> None:  # noqa: N803
        self.written = NotificationConfiguration


def _cli(argv: list[str], **clients: object) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = w.main(argv, **clients)
    return code, out.getvalue(), err.getvalue()


def test_cli_show_add_and_exit_codes() -> None:
    code, out, _ = _cli(["show", "--bucket", "b"], s3=FakeS3(CONFIG))
    assert code == 0 and "NOTE analyse_text" in out
    clash = {"LambdaFunctionConfigurations": [w.rule_to_config(CRAWL), w.rule_to_config(CRAWL._replace(id="dup"))]}
    assert _cli(["show", "--bucket", "b"], s3=FakeS3(clash))[0] == 1  # overlapping rules found
    assert _cli(["show", "--bucket", "b"], s3=FakeS3(CONFIG, fail=True))[0] == 2  # failed AWS call

    add = ["add", "--bucket", "example-bucket", "--id", CRAWL.id, "--function-arn", CRAWL.target,
           "--prefix", "analysis/", "--suffix", ".json"]
    s3, lam = FakeS3(CONFIG), FakeLambda()
    code, out, _ = _cli(add, s3=s3, lam=lam)
    assert code == 0 and s3.written is None and json.loads(out)["QueueConfigurations"]  # dry run prints merged
    code, _, _ = _cli(add + ["--yes"], s3=s3, lam=lam)
    assert code == 0 and len(s3.written["LambdaFunctionConfigurations"]) == 2 and lam.statements
    refused = ["add", "--bucket", "b", "--id", "x", "--function-arn", FN + "x", "--suffix", "t.txt"]
    assert _cli(refused, s3=FakeS3(CONFIG), lam=FakeLambda())[0] == 1


def test_cli_trace_exit_codes(tmp_path: object) -> None:
    assert _cli(["trace", "--spec", SPEC, "--bucket", "example-audio-in", "--key", "a.mp3"])[0] == 0
    assert _cli(["trace", "--spec", SPEC, "--bucket", "example-audio-in", "--key", "a.wav"])[0] == 0  # no match
    loop = os.path.join(str(tmp_path), "loop.json")
    with open(loop, "w", encoding="utf-8-sig") as f:
        json.dump({"rules": {"b": [{"id": "r", "target": "f", "suffix": ".json"}]}, "writes": {"f": [["b", "o.json"]]}}, f)
    assert _cli(["trace", "--spec", loop, "--bucket", "b", "--key", "i.json"])[0] == 1
    bad = os.path.join(str(tmp_path), "bad.json")
    with open(bad, "w", encoding="utf-8") as f:
        f.write('{"rules": {"b": [{"target": "no id"}]}}')
    assert _cli(["trace", "--spec", bad, "--bucket", "b", "--key", "k"])[0] == 2
    assert _cli(["trace", "--spec", os.path.join(str(tmp_path), "missing.json"), "--bucket", "b", "--key", "k"])[0] == 2


# ---------------------------------------------------------------- end to end
import subprocess  # noqa: E402
import sys  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "s3_event_wiring.py")
FIX = os.path.join(HERE, "fixtures", "s3_event_wiring")
NO_AWS = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
NO_AWS.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
              PYTHONDONTWRITEBYTECODE="1")


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=NO_AWS, capture_output=True, text=True,
                          timeout=60)


def test_e2e_cli_trace_ok_loop_and_bad_spec() -> None:
    ok = run("trace", "--spec", os.path.join(FIX, "pipeline_spec.json"), "--bucket", "example-audio-in", "--key", "call.mp3")
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.splitlines()[-1].strip().endswith("-> crawl")
    loop = run("trace", "--spec", os.path.join(FIX, "loop_spec.json"), "--bucket", "example-bucket", "--key", "in/a.json")
    assert loop.returncode == 1 and "LOOP: enrich" in loop.stdout
    bad = run("trace", "--spec", os.path.join(FIX, "bad_spec.json"), "--bucket", "example-bucket", "--key", "k")
    assert bad.returncode == 2 and "trace failed" in bad.stderr
    no_creds = run("show", "--bucket", "example-bucket", "--region", "us-east-1")
    assert no_creds.returncode == 2  # no credentials: a failed call, never a clean listing


def test_e2e_add_and_show_against_moto(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("moto")
    import io as _io
    import zipfile

    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        lam = boto3.client("lambda", region_name="us-east-1")
        iam = boto3.client("iam", region_name="us-east-1")
        role = iam.create_role(RoleName="example-fn-role", AssumeRolePolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                    "Action": "sts:AssumeRole"}]}))["Role"]["Arn"]
        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("app.py", "def handler(event, context):\n    return None\n")
        fn = lam.create_function(FunctionName="crawl", Runtime="python3.12", Role=role, Handler="app.handler",
                                 Code={"ZipFile": buf.getvalue()})["FunctionArn"]
        s3.create_bucket(Bucket="example-bucket")
        s3.put_bucket_notification_configuration(Bucket="example-bucket", NotificationConfiguration={
            "QueueConfigurations": [], "LambdaFunctionConfigurations": [w.rule_to_config(
                w.Rule("analyse_text", fn, ("s3:ObjectCreated:*",), "transcripts/", ".txt"))]})

        add = ["add", "--bucket", "example-bucket", "--id", "start_crawler", "--function-arn", fn,
               "--prefix", "analysis/", "--suffix", ".json"]
        assert w.main(add + ["--yes"]) == 0
        rules = w.rules_from_config(s3.get_bucket_notification_configuration(Bucket="example-bucket"))
        assert sorted(r.id for r in rules) == ["analyse_text", "start_crawler"]  # merged, not replaced
        policy = json.loads(lam.get_policy(FunctionName="crawl")["Policy"])
        assert any(st["Principal"] == {"Service": "s3.amazonaws.com"} for st in policy["Statement"])
        assert w.main(["show", "--bucket", "example-bucket"]) == 0
        clash = ["add", "--bucket", "example-bucket", "--id", "all_json", "--function-arn", fn, "--suffix", ".json"]
        assert w.main(clash + ["--yes"]) == 1  # overlaps start_crawler: refused, nothing written
        assert len(w.rules_from_config(s3.get_bucket_notification_configuration(Bucket="example-bucket"))) == 2
        assert w.main(["show", "--bucket", "no-such-bucket"]) == 2


@pytest.mark.parametrize("spec", [
    {"rules": {"b": [{"id": "r1", "target": "fn", "events": "s3:ObjectCreated:Put", "prefix": "in/"}]}},
    {"rules": {"b": [{"id": "r1", "target": "fn", "prefix": "in/"}]}, "writes": {"fn": ["b", "in/out.json"]}},
    {"rules": {"b": [{"id": "r1", "target": "fn", "prefix": 5}]}},
    {"rules": {"b": {"id": "r1", "target": "fn"}}},
    {"rules": {"b": [{"id": "r1", "target": "fn"}]}, "writes": {"fn": [["b"]]}},
])
def test_spec_shape_errors_are_bad_input(tmp_path: object, spec: dict) -> None:
    path = os.path.join(str(tmp_path), "spec.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(spec, f)
    with pytest.raises(ValueError):
        w.load_spec(path)
    assert _cli(["trace", "--spec", path, "--bucket", "b", "--key", "in/x"])[0] == 2
