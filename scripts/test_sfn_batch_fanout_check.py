"""Tests for sfn_batch_fanout_check.py. No AWS needed: the live path runs against a fake session.

Run: python -m pytest -q test_sfn_batch_fanout_check.py

The three definitions below have the shape of a pricing grid: a Lambda splits the input into chunk files,
and a Map submits one Batch job per chunk. SHIPPED is a broken template, FIXED the working version, and
FASTER the same with MaxConcurrency 10.
"""
import contextlib
import copy
import io
import json
import os
import tempfile

import sfn_batch_fanout_check as m

QUEUE = "arn:aws:batch:us-east-1:111122223333:job-queue/grid-queue"
JOBDEF_ARN = "arn:aws:batch:us-east-1:111122223333:job-definition/grid-pricing:1"
MAP, SUBMIT, SPLIT = "Fan out jobs", "Submit job", "Split input"


def _definition(max_concurrency, map_params, batch_params, queue=QUEUE, jobdef=JOBDEF_ARN):
    submit = {"Type": "Task", "Resource": "arn:aws:states:::batch:submitJob.sync", "End": True,
              "Parameters": {"JobName": "grid-chunk", "JobQueue": queue, "JobDefinition": jobdef}}
    if batch_params is not None:
        submit["Parameters"]["Parameters"] = batch_params
    return {"StartAt": SPLIT, "TimeoutSeconds": 3600, "States": {
        SPLIT: {"Type": "Task", "Resource": "arn:aws:lambda:us-east-1:111122223333:function:split-input",
                "Parameters": {"bucket.$": "$.bucket_name", "key.$": "$.input_file"},
                "ResultPath": "$.chunks", "Next": MAP},
        MAP: {"Type": "Map", "ItemsPath": "$.chunks", "MaxConcurrency": max_concurrency, "End": True,
              "Parameters": map_params, "Iterator": {"StartAt": SUBMIT, "States": {SUBMIT: submit}}}}}


FULL_CONTEXT = {"ChunkKey.$": "$$.Map.Item.Value", "bucket_name.$": "$.bucket_name",
                "output_folder.$": "$.output_folder"}
BATCH_PARAMS = {"InputFile.$": "$.ChunkKey", "BucketName.$": "$.bucket_name", "OutputFolder.$": "$.output_folder"}
SHIPPED = _definition(3, {"ChunkKey.$": "$$.Map.Item.Value"}, None, "<JOB_QUEUE_ARN>", "<JOB_DEFINITION_ARN>")
FIXED = _definition(3, FULL_CONTEXT, BATCH_PARAMS)
FASTER = _definition(10, FULL_CONTEXT, BATCH_PARAMS)
JOBDEF = {"jobDefinitionName": "grid-pricing", "type": "container", "containerProperties": {
    "image": "111122223333.dkr.ecr.us-east-1.amazonaws.com/grid:1.0",
    "command": ["run-job.sh", "Ref::InputFile", "Ref::BucketName", "Ref::OutputFolder"],
    "resourceRequirements": [{"type": "VCPU", "value": "1"}, {"type": "MEMORY", "value": "2048"}]}}


def kinds(findings):
    return {(f.severity, f.check) for f in findings}


def submit_state(asl):
    return asl["States"][MAP]["Iterator"]["States"][SUBMIT]


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = m.main(argv)
    return code, out.getvalue(), err.getvalue()


def test_shipped_definition_is_not_runnable():
    found = m.lint_asl(SHIPPED) + m.check_job_definition(SHIPPED, JOBDEF)
    assert sum(f.check == "asl.placeholder" for f in found) == 2                   # queue + definition ARNs
    unbound = sorted(f.where.split("Ref::")[1] for f in found if f.check == "batch.ref_unbound")
    assert unbound == ["BucketName", "InputFile", "OutputFolder"]


def test_fixed_definitions_have_no_high():
    for asl in (FIXED, FASTER):
        found = m.lint_asl(asl) + m.check_job_definition(asl, JOBDEF)
        assert not [f for f in found if f.severity == "HIGH"], found
        assert ("WARN", "task.no_retry") in kinds(found) and ("INFO", "task.lambda_direct") in kinds(found)


def test_map_context_and_literal_paths():
    broken = copy.deepcopy(FIXED)
    del broken["States"][MAP]["Parameters"]["bucket_name.$"]                            # forget to pass it in
    found = m.lint_asl(broken)
    assert ("HIGH", "map.missing_context") in kinds(found)
    assert any("BucketName.$" in f.where and "bucket_name" in f.message for f in found)
    literal = copy.deepcopy(FIXED)
    p = submit_state(literal)["Parameters"]["Parameters"]
    p["InputFile"] = p.pop("InputFile.$")                                              # "$.ChunkKey" without .$
    assert ("HIGH", "asl.path_not_resolved") in kinds(m.lint_asl(literal))
    whole_item = copy.deepcopy(FIXED)
    del whole_item["States"][MAP]["Parameters"]                                        # item passed as-is
    assert ("HIGH", "map.missing_context") not in kinds(m.lint_asl(whole_item))


def test_map_settings_and_bad_input():
    unbounded = copy.deepcopy(FIXED)
    unbounded["States"][MAP]["MaxConcurrency"] = 0
    unbounded["States"][MAP]["ItemsPath"] = "$.not_written"
    got = kinds(m.lint_asl(unbounded))
    assert {("WARN", "map.unbounded"), ("WARN", "map.items_source")} <= got
    no_queue = copy.deepcopy(FIXED)
    del submit_state(no_queue)["Parameters"]["JobQueue"]
    assert ("HIGH", "batch.missing_field") in kinds(m.lint_asl(no_queue))
    for bad in ({}, {"States": {}}, [1]):
        try:
            m.lint_asl(bad)
            raise AssertionError("accepted non-ASL input")
        except ValueError:
            pass
    jd_defaults = dict(JOBDEF, parameters={"InputFile": "x", "BucketName": "b", "OutputFolder": "o"})
    assert not [f for f in m.check_job_definition(SHIPPED, jd_defaults) if f.check == "batch.ref_unbound"]
    described = {"jobDefinitions": [dict(JOBDEF, revision=1, status="INACTIVE"), dict(JOBDEF, revision=2)]}
    assert m.load_job_definition(described)["revision"] == 2


def test_job_definition_without_a_submit_state_is_not_silent():
    nosubmit = {"StartAt": "A", "States": {"A": {"Type": "Pass", "End": True}}}
    assert kinds(m.check_job_definition(nosubmit, JOBDEF)) == {("INFO", "batch.no_submit")}


def test_plan_sizing():
    s, f = m.plan(FIXED, items=24, chunk=10, job_minutes=1.5, max_vcpus=512)            # a small run
    assert (s["jobs"], s["concurrency"], s["waves"]) == (3, 3, 1) and f == []
    s, f = m.plan(FIXED, items=1001, chunk=10, job_minutes=2, max_vcpus=512)            # 101 jobs, 3 at a time
    assert (s["jobs"], s["waves"]) == (101, 34) and ("HIGH", "plan.timeout") in kinds(f)
    s, f = m.plan(FASTER, items=1001, chunk=10, job_minutes=2, max_vcpus=512)           # 10 at a time
    assert (s["jobs"], s["concurrency"], s["waves"], s["est_minutes"]) == (101, 10, 11, 22.0) and f == []
    s, f = m.plan(FASTER, items=1001, chunk=10, job_minutes=2, max_vcpus=4, vcpus_per_job=1)  # capacity-bound
    assert s["concurrency"] == 4 and ("INFO", "plan.capacity") in kinds(f)
    s, f = m.plan(FASTER, items=100000, chunk=1, job_minutes=None, max_vcpus=None)      # 100k S3 keys inline
    assert ("HIGH", "plan.payload") in kinds(f)
    unbounded = copy.deepcopy(FASTER)
    del unbounded["States"][MAP]["MaxConcurrency"]
    assert m.plan(unbounded, items=1001, chunk=10, job_minutes=2, max_vcpus=512)[0]["concurrency"] == 40


def test_cli_and_exit_codes():
    with tempfile.TemporaryDirectory() as tmp:
        p = lambda n: os.path.join(tmp, n)  # noqa: E731
        for name, doc in (("shipped.json", SHIPPED), ("faster.json", FASTER), ("jd.json", JOBDEF)):
            with open(p(name), "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
        code, out, _ = run_cli(["--asl", p("shipped.json"), "--job-definition", p("jd.json")])
        assert code == 1 and "asl.placeholder" in out
        code, out, _ = run_cli(["--asl", p("faster.json"), "--job-definition", p("jd.json"), "--items", "1001",
                                "--job-minutes", "2", "--max-vcpus", "512", "--json"])
        doc = json.loads(out)
        assert code == 0 and doc["plan"]["jobs"] == 101 and doc["plan"]["waves"] == 11
        assert run_cli(["--asl", p("faster.json"), "--fail-on", "WARN"])[0] == 1
        with open(p("junk.json"), "w", encoding="utf-8") as fh:
            fh.write("{")
        assert run_cli(["--asl", p("junk.json")])[0] == 2
        assert run_cli(["--asl", p("faster.json"), "--state-machine-arn", "arn:x"])[0] == 2
        assert run_cli(["--asl", p("faster.json"), "--items", "0"])[0] == 2
        with open(p("utf16.json"), "wb") as fh:                                       # PowerShell 5 `>` output
            fh.write(json.dumps(FASTER).encode("utf-16"))
        assert run_cli(["--asl", p("utf16.json")])[0] == 0


class _Client:
    def __init__(self, calls, definition):
        self.calls, self.definition = calls, definition

    def describe_state_machine(self, stateMachineArn):
        self.calls.append(("sfn", stateMachineArn))
        return {"definition": json.dumps(self.definition)}

    def describe_job_definitions(self, jobDefinitions=None, jobDefinitionName=None, status=None):
        self.calls.append(("batch", (jobDefinitions or [jobDefinitionName])[0]))
        if jobDefinitionName == "missing":
            return {"jobDefinitions": []}
        return {"jobDefinitions": [dict(JOBDEF, revision=1, status="ACTIVE")]}


class _Session:
    def __init__(self, definition=FASTER):
        self.calls, self.definition = [], definition

    def client(self, name, region_name=None):
        return _Client(self.calls, self.definition)


def test_live_mode_with_fake_session():
    s = _Session()
    asl, jd, notes = m.fetch_live("arn:aws:states:us-east-1:111122223333:stateMachine:grid", "us-east-1", session=s)
    assert asl["States"][MAP]["MaxConcurrency"] == 10 and jd["jobDefinitionName"] == "grid-pricing"
    assert [c[0] for c in s.calls] == ["sfn", "batch"] and s.calls[1][1] == JOBDEF_ARN
    assert notes == []
    bare = copy.deepcopy(FASTER)
    submit_state(bare)["Parameters"]["JobDefinition"] = "missing"                     # bare name, not found
    s = _Session(bare)
    _, jd, notes = m.fetch_live("arn:x", "us-east-1", session=s)
    assert jd is None and kinds(notes) == {("INFO", "batch.definition_not_found")} and s.calls[1] == ("batch", "missing")


def test_step_functions_semantics():
    def mapped(iterator, selector=None, **extra):
        st = {"Type": "Map", "ItemsPath": "$.items", "MaxConcurrency": 2, "End": True,
              "Iterator": iterator, **extra}
        if selector is not None:
            st["ItemSelector"] = selector
        return {"StartAt": "M", "States": {"M": st}}

    submit = {"Type": "Task", "Resource": "arn:aws:states:::batch:submitJob.sync", "End": True, "Retry": [{}],
              "Parameters": {"JobName.$": "$.name", "JobQueue": "q", "JobDefinition": "grid-pricing"}}
    lam = {"Type": "Task", "Resource": "arn:aws:states:::lambda:invoke", "Next": "S", "Retry": [{}],
           "Parameters": {"Payload.$": "$.id"}}
    # only the iterator's first state sees the ItemSelector output
    two = mapped({"StartAt": "L", "States": {"L": lam, "S": submit}}, {"id.$": "$$.Map.Item.Value"})
    assert ("HIGH", "map.missing_context") not in kinds(m.lint_asl(two))
    first = mapped({"StartAt": "S", "States": {"S": submit}}, {"id.$": "$$.Map.Item.Value"})
    assert ("HIGH", "map.missing_context") in kinds(m.lint_asl(first))
    # a nested Map uses the innermost Map's selector
    inner = {"Type": "Map", "ItemsPath": "$.xs", "MaxConcurrency": 2, "End": True,
             "ItemSelector": {"name.$": "$$.Map.Item.Value"}, "Iterator": {"StartAt": "S", "States": {"S": submit}}}
    nested = mapped({"StartAt": "I", "States": {"I": inner}}, {"xs.$": "$$.Map.Item.Value"})
    assert ("HIGH", "map.missing_context") not in kinds(m.lint_asl(nested))
    # Batch parameters chosen at run time -> no false Ref:: findings
    dyn = copy.deepcopy(FIXED)
    sj = submit_state(dyn)["Parameters"]
    sj["Parameters.$"] = "$.bp"
    del sj["Parameters"]
    got = kinds(m.check_job_definition(dyn, JOBDEF))
    assert ("INFO", "batch.dynamic") in got and ("HIGH", "batch.ref_unbound") not in got
    # exact definition-name match, not substring
    other = copy.deepcopy(SHIPPED)
    submit_state(other)["Parameters"]["JobDefinition"] = \
        "arn:aws:batch:us-east-1:111122223333:job-definition/grid-pricing-big:2"
    assert kinds(m.check_job_definition(other, JOBDEF)) == {("INFO", "batch.other_definition")}
    assert m._definition_name("arn:aws:batch:r:a:job-definition/n:3") == "n" == m._definition_name("n:3")
    # multi-node and EKS definitions
    mnp = {"jobDefinitionName": "grid-pricing", "nodeProperties": {"nodeRangeProperties": [
        {"container": {"command": ["run", "Ref::InputFile"], "resourceRequirements": [{"type": "VCPU", "value": "4"}]}}]}}
    assert kinds(m.check_job_definition(SHIPPED, mnp)) == {("HIGH", "batch.ref_unbound")} and m.job_vcpus(mnp) == 4
    eks = {"jobDefinitionName": "grid-pricing", "eksProperties": {"podProperties": {"containers": [
        {"command": ["run"], "args": ["Ref::BucketName"], "resources": {"requests": {"cpu": "500m"}}}]}}}
    assert ("HIGH", "batch.ref_unbound") in kinds(m.check_job_definition(SHIPPED, eks)) and m.job_vcpus(eks) == 0.5
    # MaxConcurrencyPath / ToleratedFailure*Path
    dynmap = copy.deepcopy(FIXED)
    fan = dynmap["States"][MAP]
    del fan["MaxConcurrency"]
    fan["MaxConcurrencyPath"] = "$.max"
    fan["ToleratedFailurePercentagePath"] = "$.tol"
    got = kinds(m.lint_asl(dynmap))
    assert ("WARN", "map.unbounded") not in got and ("INFO", "map.fail_fast") not in got
    # a state without ResultPath replaces $, so ItemsPath may read anything it returns
    nores = copy.deepcopy(FIXED)
    del nores["States"][SPLIT]["ResultPath"]
    nores["States"][MAP]["ItemsPath"] = "$.Payload.jobs"
    assert ("WARN", "map.items_source") not in kinds(m.lint_asl(nores))
    # Distributed Map: no payload advice
    dist = copy.deepcopy(FASTER)
    dist["States"][MAP]["ItemReader"] = {"Resource": "arn:aws:states:::s3:listObjectsV2"}
    assert ("HIGH", "plan.payload") not in kinds(m.plan(dist, 100000, 1, None, None)[1])
    # hyphenated keys; fire-and-forget plan; .sync:2 waits too
    assert m._top_field("$.job-list[0]") == "job-list" and m._top_field("$['a b'].c") == "a b"
    fire = copy.deepcopy(FASTER)
    submit_state(fire)["Resource"] = "arn:aws:states:::batch:submitJob"
    s, f = m.plan(fire, 1001, 10, 30, 512)
    assert ("INFO", "plan.no_wait") in kinds(f) and "est_minutes" not in s
    v2 = copy.deepcopy(FASTER)
    submit_state(v2)["Resource"] = "arn:aws:states:::states:startExecution.sync:2"
    assert ("HIGH", "plan.timeout") in kinds(m.plan(v2, 1001, 10, 30, 512)[1])
    state_dyn = copy.deepcopy(FIXED)
    sub = submit_state(state_dyn)
    del sub["Parameters"]
    sub["Parameters.$"] = "$.submit"                                                     # whole Task parameters
    assert kinds(m.check_job_definition(state_dyn, JOBDEF)) == {("INFO", "batch.dynamic")}


def test_definition_without_a_map_still_lints():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "nomap.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"StartAt": "A", "States": {"A": {"Type": "Pass", "End": True}}}, fh)
        code, out, _ = run_cli(["--asl", path, "--items", "5"])
        assert code == 0 and "plan.skipped" in out                               # lint still reported
        assert run_cli(["--asl", path, "--items", "5", "--job-minutes", "-1"])[0] == 2


# ---------------------------------------------------------------- end to end: CLI subprocess, and moto for the live path

import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

SCRIPT = Path(__file__).with_name("sfn_batch_fanout_check.py")
FIX = Path("fixtures") / "sfn_batch_fanout_check"  # relative to cwd = the scripts folder


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, timeout=120)


def test_e2e_shipped_faster_and_bad_input():
    r = cli("--asl", FIX / "shipped.asl.json", "--job-definition", FIX / "job_definition.json")
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stdout.count("asl.placeholder") == 2 and r.stdout.count("batch.ref_unbound") == 3
    assert "summary: 5 HIGH" in r.stdout
    r = cli("--asl", FIX / "faster.asl.json", "--job-definition", FIX / "job_definition.json", "--items", "1001",
            "--job-minutes", "2", "--max-vcpus", "512")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "plan: map=Fan out jobs, jobs=101, concurrency=10, waves=11" in r.stdout and "est_minutes=22.0" in r.stdout
    r = cli("--asl", FIX / "not_asl.json")
    assert r.returncode == 2 and "StartAt" in r.stderr
    assert cli("--asl", FIX / "faster.asl.json", "--items", "0").returncode == 2


@pytest.fixture
def aws(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3


def _deploy(boto3, definition, name):
    """Register the job definition, point the definition's submitJob at it, create the state machine."""
    batch = boto3.client("batch", region_name="us-east-1")
    jd_arn = batch.register_job_definition(jobDefinitionName=JOBDEF["jobDefinitionName"], type="container",
                                           containerProperties=JOBDEF["containerProperties"])["jobDefinitionArn"]
    asl = copy.deepcopy(definition)
    submit_state(asl)["Parameters"]["JobDefinition"] = jd_arn
    sfn = boto3.client("stepfunctions", region_name="us-east-1")
    return sfn.create_state_machine(name=name, definition=json.dumps(asl),
                                    roleArn="arn:aws:iam::123456789012:role/sfn-batch")["stateMachineArn"]


def test_moto_live_definition_and_job_definition(aws):
    arn = _deploy(aws, FASTER, "grid-faster")
    code, out, _ = run_cli(["--state-machine-arn", arn, "--region", "us-east-1", "--items", "1001",
                            "--job-minutes", "2", "--max-vcpus", "512", "--json"])
    doc = json.loads(out)
    assert code == 0 and doc["plan"]["waves"] == 11
    assert not [f for f in doc["findings"] if f["check"] in ("batch.ref_unbound", "batch.definition_not_found")]


def test_moto_live_finds_unbound_refs_through_the_real_job_definition(aws):
    no_params = copy.deepcopy(FIXED)
    del submit_state(no_params)["Parameters"]["Parameters"]
    arn = _deploy(aws, no_params, "grid-unbound")
    code, out, _ = run_cli(["--state-machine-arn", arn, "--region", "us-east-1"])
    assert code == 1 and out.count("batch.ref_unbound") == 3, out
    code, _, err = run_cli(["--state-machine-arn", arn.replace("grid-unbound", "missing"), "--region", "us-east-1"])
    assert code == 2 and "error:" in err


# ---------------------------------------------------------------- review round

def test_distributed_map_without_max_concurrency_plans_10000_children():
    dist = copy.deepcopy(FASTER)
    fan = dist["States"][MAP]
    del fan["MaxConcurrency"]
    fan["ItemReader"] = {"Resource": "arn:aws:states:::s3:listObjectsV2"}
    dist["TimeoutSeconds"] = 600
    s, f = m.plan(dist, items=100000, chunk=1, job_minutes=5, max_vcpus=None)
    assert (s["concurrency"], s["waves"]) == (10000, 10) and ("HIGH", "plan.timeout") in kinds(f)


def test_jsonata_state_with_arguments_is_not_missing_fields():
    js = copy.deepcopy(FIXED)
    st = submit_state(js)
    st["QueryLanguage"] = "JSONata"
    del st["Parameters"]
    st["Arguments"] = {"JobName": "grid-chunk", "JobQueue": QUEUE, "JobDefinition": JOBDEF_ARN,
                       "Parameters": {"InputFile": "{% $states.input.ChunkKey %}"}}
    assert ("HIGH", "batch.missing_field") not in kinds(m.lint_asl(js))
    st["Arguments"] = "{% $states.input.submit %}"                 # the whole request from an expression
    assert ("HIGH", "batch.missing_field") not in kinds(m.lint_asl(js))
    del st["Arguments"]                                             # truly missing: still reported
    assert ("HIGH", "batch.missing_field") in kinds(m.lint_asl(js))


def test_live_lookup_by_arn_without_revision_queries_by_name():
    norev = copy.deepcopy(FASTER)
    submit_state(norev)["Parameters"]["JobDefinition"] = "arn:aws:batch:us-east-1:111122223333:job-definition/grid-pricing"
    s = _Session(norev)
    _, jd, _ = m.fetch_live("arn:x", "us-east-1", session=s)
    assert s.calls[1] == ("batch", "grid-pricing") and jd["jobDefinitionName"] == "grid-pricing"
