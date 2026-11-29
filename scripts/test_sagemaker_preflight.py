"""Tests for sagemaker_preflight.py: unit tests, regression tests for review findings, the CLI end to end as a
subprocess on fixtures/sagemaker_preflight/, and real AWS response shapes from moto (ECR get-repository-policy,
SageMaker describe-model and describe-training-job) fed through the CLI.
Run: python -m pytest -q test_sagemaker_preflight.py"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import sagemaker_preflight as m

SCRIPTS = Path(__file__).resolve().parent
SCRIPT = SCRIPTS / "sagemaker_preflight.py"
FIX = Path("fixtures") / "sagemaker_preflight"  # relative to SCRIPTS, the subprocess cwd
BOM = chr(0xFEFF)
TGI_IMAGE = "111122223333.dkr.ecr.us-east-1.amazonaws.com/huggingface-pytorch-tgi-inference:2.1-gpu"
APP_IMAGE = "111122223333.dkr.ecr.us-east-1.amazonaws.com/inference-repo:v1.0-stable"
GOOD_TGI = {"HF_MODEL_ID": "example-org/example-7b-instruct", "SM_NUM_GPUS": "1",
            "MAX_INPUT_LENGTH": "2048", "MAX_TOTAL_TOKENS": "4096"}
PULL = {"Sid": "AllowSageMakerPull", "Effect": "Allow", "Principal": {"Service": "sagemaker.amazonaws.com"},
        "Action": list(m.PULL_ACTIONS)}
RANGES = ["epochs=[1,100]", "learning_rate=(0,0.1]"]


def model(image=TGI_IMAGE, **env):
    return {"ModelName": "example-model", "PrimaryContainer": {"Image": image, "Environment": env}}


def policy(*statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}


def run(*argv, doc=None):
    """main() in process on doc written to a temp file (or on argv alone) -> (exit code, stdout+stderr)."""
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "in.json")
        if doc is not None:
            with open(path, "w", encoding="utf-8") as f:
                f.write(doc if isinstance(doc, str) else json.dumps(doc, default=str))
        args = [a.replace("{file}", path) for a in argv]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = m.main(args)
    return code, out.getvalue()


# ------------------------------------------------------------------ model containers

def test_fixed_tgi_model_has_no_findings():
    assert m.check_models(model(**GOOD_TGI), gpus=1) == []


def test_broken_tgi_settings_are_each_reported():
    found = m.check_models(model(**{**GOOD_TGI, "SM_NUM_GPUS": "0", "MAX_TOTAL_TOKENS": "1024"}), gpus=1)
    assert len(found) == 2, found
    assert any("SM_NUM_GPUS='0'" in f for f in found)
    assert any("MAX_TOTAL_TOKENS=1024 must be greater than MAX_INPUT_LENGTH=2048" in f for f in found)


def test_tgi_edges():
    assert m.check_models(model(**{**GOOD_TGI, "MAX_TOTAL_TOKENS": "2048"}))  # equal is not enough
    assert m.check_models(model(**{**GOOD_TGI, "SM_NUM_GPUS": "4"}), gpus=1) == [
        "container 0: SM_NUM_GPUS=4 but the instance has 1 GPU(s)"]
    assert m.check_models(model(**{**GOOD_TGI, "SM_NUM_GPUS": "4"})) == []  # no --gpus, no upper bound
    assert m.check_models(model(**{**GOOD_TGI, "SM_NUM_GPUS": "one"}))
    env = {k: v for k, v in GOOD_TGI.items() if k != "MAX_INPUT_LENGTH"}
    assert m.check_models(model(**{**env, "MAX_INPUT_TOKENS": "4096"}))  # the current name is checked too
    assert m.check_models(model(**{k: v for k, v in GOOD_TGI.items() if k != "SM_NUM_GPUS"})) == []  # all GPUs
    assert m.check_models(model(**{**GOOD_TGI, "MAX_TOTAL_TOKENS": "lots"}))
    no_id = m.check_models(model(**{k: v for k, v in GOOD_TGI.items() if k != "HF_MODEL_ID"}))
    assert no_id == ["container 0: HF_MODEL_ID is not set: the TGI SageMaker entrypoint exits without it"]
    assert m.check_models(model(**{**GOOD_TGI, "HF_MODEL_ID": " "})) == ["container 0: HF_MODEL_ID is empty"]


def test_custom_container_workers_tag_and_empty_values():
    assert m.check_models(model(APP_IMAGE, MODEL_SERVER_WORKERS="1"), expect_tag="v1.0-stable") == []
    found = m.check_models(model(APP_IMAGE.replace("stable", "beta"), MODEL_SERVER_WORKERS="0"),
                           expect_tag="v1.0-stable")
    assert len(found) == 2 and "MODEL_SERVER_WORKERS='0'" in found[0] and "v1.0-beta" in found[1]
    assert m.check_models(model(APP_IMAGE, MODEL_SERVER_WORKERS="")) == ["container 0: MODEL_SERVER_WORKERS is empty"]
    assert m.check_models(model(APP_IMAGE, SAGEMAKER_GUNICORN_WORKERS="two"))
    assert m.check_models(model(APP_IMAGE, OTHER=None)) == ["container 0: OTHER is empty"]
    assert m.check_models(model(APP_IMAGE)) == []  # a custom image isn't held to the TGI rules


def test_image_tag_parsing():
    assert m.image_tag("host:5000/team/repo:1.2") == "1.2"
    assert m.image_tag("repo") is None
    assert m.image_tag("repo@sha256:abc") == "sha256:abc"
    assert m.check_models(model("repo"), expect_tag="v1") == ["container 0: image tag is (none), expected v1"]


def test_model_input_shapes():
    multi = {"Containers": [{"ContainerHostname": "pre", "Image": APP_IMAGE, "Environment": {"A": ""}},
                            {"Image": APP_IMAGE}]}
    assert m.check_models(multi) == ["pre: A is empty"]
    assert m.check_models({"Image": APP_IMAGE, "Environment": {"MODEL_SERVER_WORKERS": "0"}})
    for bad in ({}, {"Containers": ["x"]}, {"PrimaryContainer": {"Image": "x", "Environment": []}}, []):
        with pytest.raises(ValueError):
            m.check_models(bad)


# ------------------------------------------------------------------ ECR repository policy

def test_docs_pull_statement_passes_and_missing_policy_fails():
    assert m.check_ecr_pull_policy(policy(PULL)) == []
    assert m.check_ecr_pull_policy({"policyText": json.dumps(policy(PULL))}) == []  # get-repository-policy
    assert m.check_ecr_pull_policy(policy({**PULL, "Action": "ecr:*"})) == []
    assert m.check_ecr_pull_policy({"Version": "2012-10-17", "Statement": PULL}) == []  # a single dict
    assert len(m.check_ecr_pull_policy(policy())) == 3


def test_partial_wildcard_conditional_and_star_grants():
    part = m.check_ecr_pull_policy(policy({**PULL, "Action": ["ecr:BatchGetImage"]}))
    assert len(part) == 2 and all("no Allow" in f for f in part)
    star = m.check_ecr_pull_policy(policy({**PULL, "Principal": "*"}))
    assert len(star) == 3 and "Principal *" in star[0]
    cond = m.check_ecr_pull_policy(policy({**PULL, "Condition": {"StringEquals": {"aws:SourceAccount": "1"}}}))
    assert len(cond) == 3 and "Condition" in cond[0]
    listed = {**PULL, "Principal": {"Service": ["lambda.amazonaws.com", "sagemaker.amazonaws.com"]}}
    assert m.check_ecr_pull_policy(policy(listed)) == []


def test_denies_that_could_match_sagemaker():
    vpce_deny = {"Sid": "DenyOutsideVpce", "Effect": "Deny", "Principal": "*", "Action": "ecr:*",
                 "Condition": {"StringNotEquals": {"aws:SourceVpce": "vpce-0abc1234"}}}
    found = m.check_ecr_pull_policy(policy(PULL, vpce_deny))
    assert len(found) == 1 and "DenyOutsideVpce" in found[0] and "Condition" in found[0]
    hard = {"Effect": "Deny", "Principal": {"Service": "sagemaker.amazonaws.com"}, "Action": "ecr:BatchGetImage"}
    assert m.check_ecr_pull_policy(policy(PULL, hard)) == [
        "statement 1: a Deny that can match SageMaker covers ['ecr:BatchGetImage']"]
    other = {"Effect": "Deny", "Principal": {"AWS": "arn:aws:iam::111122223333:role/x"}, "Action": "ecr:*"}
    assert m.check_ecr_pull_policy(policy(PULL, other)) == []
    push_only = {"Effect": "Deny", "Principal": "*", "Action": ["ecr:PutImage"]}
    assert m.check_ecr_pull_policy(policy(PULL, push_only)) == []
    not_action = {"Effect": "Deny", "Principal": "*", "NotAction": ["ecr:BatchGetImage"]}
    assert len(m.check_ecr_pull_policy(policy(PULL, not_action))) == 1  # it denies the two other pull calls


def test_unparseable_policies_raise():
    for bad in ({}, {"policyText": "{}"}, [], {"Statement": ["x"]}):
        with pytest.raises((ValueError, AttributeError)):
            m.check_ecr_pull_policy(bad)


# ------------------------------------------------------------------ hyperparameters

def test_failed_job_values_and_their_fix():
    assert len(m.check_hyperparameters({"HyperParameters": {"epochs": "0", "learning_rate": "10.0"}}, RANGES)) == 2
    assert m.check_hyperparameters({"HyperParameters": {"epochs": "1", "learning_rate": "0.0001"}}, RANGES) == []
    assert m.check_hyperparameters({"epochs": '"100"', "learning_rate": '"0.1"'}, RANGES) == []  # SDK v2 quoting


def test_range_ends_missing_and_non_numbers():
    assert m.check_hyperparameters({"learning_rate": "0"}, ["learning_rate=(0,0.1]"]) == [
        "learning_rate=0 is outside (0,0.1]"]
    assert m.check_hyperparameters({"x": "5"}, ["x=[1,5)"]) == ["x=5 is outside [1,5)"]
    assert m.check_hyperparameters({}, ["x=[1,5]"]) == ["x: not set"]
    assert m.check_hyperparameters({"x": "abc"}, ["x=[1,5]"]) == ["x='abc': not a number"]
    assert m.check_hyperparameters({"x": "nan"}, ["x=[1,5]"]) and m.check_hyperparameters({"x": "inf"}, ["x=[1,inf]"])
    assert m.parse_range(" lr = ( 0 , 1e-1 ] ") == ("lr", 0.0, 0.1, False, True)
    for bad in ("x", "x=[1,5", "x=[5,1]", "x=[a,b]", "x=[nan,1]"):
        with pytest.raises(ValueError):
            m.parse_range(bad)


# ------------------------------------------------------------------ regression tests for review findings

def test_both_input_token_names_are_checked():
    """Only MAX_INPUT_TOKENS was compared, so a too-large legacy MAX_INPUT_LENGTH next to it passed."""
    env = {"HF_MODEL_ID": "x", "MAX_INPUT_TOKENS": "1024", "MAX_INPUT_LENGTH": "8192", "MAX_TOTAL_TOKENS": "4096"}
    assert m.check_models(model(**env)) == [
        "container 0: MAX_INPUT_TOKENS and MAX_INPUT_LENGTH are both set: the TGI launcher refuses to start; "
        "keep only MAX_INPUT_TOKENS",
        "container 0: MAX_TOTAL_TOKENS=4096 must be greater than MAX_INPUT_LENGTH=8192 "
        "(the total is the prompt plus the generated tokens)"]
    both_ok = {**env, "MAX_INPUT_LENGTH": "1024"}  # equal and small: still both set
    assert [f for f in m.check_models(model(**both_ok)) if "both set" in f]
    assert m.check_models(model(**{k: v for k, v in env.items() if k != "MAX_INPUT_LENGTH"})) == []


def test_counts_must_be_plain_digits():
    """" 1", "4096 " and "1_024" passed int() but aren't counts a launcher accepts."""
    for value in (" 1", "1 ", "1_0", "+1", "1.0"):
        assert m.check_models(model(**{**GOOD_TGI, "SM_NUM_GPUS": value})), value
    assert m.check_models(model(**{**GOOD_TGI, "MAX_TOTAL_TOKENS": "4_096"}))
    assert m.check_models(model(APP_IMAGE, MODEL_SERVER_WORKERS=" 2"))


def test_deeply_nested_json_is_bad_input():
    """RecursionError escaped main(), so a crash exited 1 and read as findings."""
    code, text = run("model", "{file}", doc="[" * 100_000 + "]" * 100_000)
    assert code == 2 and "RecursionError" in text


def test_range_message_keeps_the_bounds_as_written():
    """:g printed [1,1.23457e+06], which looks like it contains 1234568."""
    assert m.check_hyperparameters({"x": "1234568"}, ["x=[1,1234567]"]) == ["x=1234568 is outside [1,1234567]"]
    assert m.check_hyperparameters({"x": "0"}, ["x = ( 0 , 0.1 ]"]) == ["x=0 is outside (0,0.1]"]


# ------------------------------------------------------------------ in-process CLI

def test_cli_exit_codes(monkeypatch):
    assert run("model", "{file}", "--gpus", "1", doc=model(**GOOD_TGI))[0] == 0
    code, text = run("model", "{file}", doc=model(**{**GOOD_TGI, "SM_NUM_GPUS": "0"}))
    assert code == 1 and "SM_NUM_GPUS" in text
    assert run("ecr-policy", "{file}", doc=policy(PULL))[0] == 0
    assert run("ecr-policy", "{file}", doc=policy())[0] == 1
    assert run("hyperparameters", "{file}", "--range", "epochs=[1,100]", doc={"epochs": "0"})[0] == 1
    assert run("hyperparameters", "{file}", "--range", "epochs=[1,100]", doc={"epochs": "3"})[0] == 0
    assert run("model", "{file}", doc="{not json")[0] == 2
    assert run("model", "{file}", doc=BOM + json.dumps(model(**GOOD_TGI)))[0] == 0  # BOM from PowerShell
    assert run("model", "{file}", doc={"nothing": 1})[0] == 2
    assert run("ecr-policy", "{file}", doc={"policyText": "{}"})[0] == 2
    assert run("ecr-policy", "{file}", doc={"Statement": ["x"]})[0] == 2
    assert run("hyperparameters", "{file}", "--range", "bad", doc={})[0] == 2
    assert run("model", os.path.join(tempfile.gettempdir(), "no-such-dir", "x.json"))[0] == 2
    monkeypatch.setattr("sys.stdin", io.StringIO(BOM + json.dumps(policy(PULL))))
    assert run("ecr-policy", "-")[0] == 0


def test_cli_bad_arguments_exit_2():
    for argv in ([], ["model"], ["hyperparameters", "x.json"], ["model", "x.json", "--gpus", "one"]):
        with pytest.raises(SystemExit) as exc:
            m.main(argv)
        assert exc.value.code == 2


# ------------------------------------------------------------------ end to end: the script as a subprocess

def cli(*args, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(PYTHONDONTWRITEBYTECODE="1", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=SCRIPTS, env=env, input=stdin,
                          capture_output=True, text=True, timeout=60)


def test_e2e_model():
    r = cli("model", str(FIX / "model_tgi_ok.json"), "--gpus", "1")
    assert (r.returncode, r.stdout.strip()) == (0, "model: no findings"), r.stderr
    r = cli("model", str(FIX / "model_tgi_broken.json"), "--gpus", "1")
    assert r.returncode == 1
    assert "container 0: SM_NUM_GPUS='0'" in r.stdout and "MAX_TOTAL_TOKENS=1024 must be greater" in r.stdout
    r = cli("model", str(FIX / "model_custom_broken.json"), "--expect-tag", "v1.0-stable")
    assert r.returncode == 1 and len(r.stdout.splitlines()) == 3
    assert "LOG_LEVEL is empty" in r.stdout and "MODEL_SERVER_WORKERS='0'" in r.stdout
    assert "image tag is v1.0-beta, expected v1.0-stable" in r.stdout


def test_e2e_ecr_policy_from_file_and_stdin():
    r = cli("ecr-policy", str(FIX / "ecr_policy_allows_sagemaker.json"))
    assert (r.returncode, r.stdout.strip()) == (0, "ecr-policy: no findings"), r.stderr
    r = cli("ecr-policy", str(FIX / "ecr_policy_admin_only.json"))
    assert r.returncode == 1 and r.stdout.count("no Allow for sagemaker.amazonaws.com") == 3
    piped = (SCRIPTS / FIX / "ecr_policy_allows_sagemaker.json").read_text(encoding="utf-8")
    assert cli("ecr-policy", "-", stdin=piped).returncode == 0


def test_e2e_hyperparameters():
    ranges = ["--range", "epochs=[1,100]", "--range", "learning_rate=(0,0.1]"]
    r = cli("hyperparameters", str(FIX / "training_job_fixed.json"), *ranges)
    assert (r.returncode, r.stdout.strip()) == (0, "hyperparameters: no findings"), r.stderr
    r = cli("hyperparameters", str(FIX / "training_job_failed.json"), *ranges)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["epochs=0 is outside [1,100]", "learning_rate=10.0 is outside (0,0.1]"]


def test_e2e_bad_input_and_arguments_exit_2():
    r = cli("model", str(FIX / "not_json.txt"))
    assert r.returncode == 2 and "model failed: JSONDecodeError" in r.stderr
    r = cli("ecr-policy", str(FIX / "model_tgi_ok.json"))
    assert r.returncode == 2 and "no Statement found" in r.stderr
    r = cli("hyperparameters", str(FIX / "training_job_fixed.json"))
    assert r.returncode == 2 and "--range" in r.stderr
    assert cli("--help").returncode == 0


# ------------------------------------------------------------------ real AWS response shapes, from moto

@pytest.fixture()
def aws(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3


def _as_cli_output(resp: dict) -> dict:
    """What `aws ... > file.json` would hold: the response without ResponseMetadata."""
    return {k: v for k, v in resp.items() if k != "ResponseMetadata"}


def test_moto_get_repository_policy_output(aws):
    ecr = aws.client("ecr", region_name="us-east-1")
    for repo, doc in (("example-repo", policy(PULL)),
                      ("example-admin-only", policy({"Sid": "Admin", "Effect": "Allow",
                                                     "Principal": {"AWS": "arn:aws:iam::123456789012:root"},
                                                     "Action": "ecr:*"}))):
        ecr.create_repository(repositoryName=repo)
        ecr.set_repository_policy(repositoryName=repo, policyText=json.dumps(doc))
    ok = _as_cli_output(ecr.get_repository_policy(repositoryName="example-repo"))
    assert isinstance(ok["policyText"], str)  # the shape the script unwraps
    assert run("ecr-policy", "{file}", doc=ok)[0] == 0
    code, text = run("ecr-policy", "{file}", doc=_as_cli_output(ecr.get_repository_policy(
        repositoryName="example-admin-only")))
    assert code == 1 and "no Allow for sagemaker.amazonaws.com" in text


def test_moto_describe_model_output(aws):
    sm = aws.client("sagemaker", region_name="us-east-1")
    role = "arn:aws:iam::123456789012:role/example-sagemaker-role"
    sm.create_model(ModelName="example-llm-ok", ExecutionRoleArn=role,
                    PrimaryContainer={"Image": TGI_IMAGE, "Environment": GOOD_TGI})
    sm.create_model(ModelName="example-llm-broken", ExecutionRoleArn=role,
                    PrimaryContainer={"Image": TGI_IMAGE,
                                      "Environment": {**GOOD_TGI, "SM_NUM_GPUS": "0", "MAX_TOTAL_TOKENS": "1024"}})
    ok = _as_cli_output(sm.describe_model(ModelName="example-llm-ok"))
    assert run("model", "{file}", "--gpus", "1", doc=ok)[0] == 0
    code, text = run("model", "{file}", "--gpus", "1",
                     doc=_as_cli_output(sm.describe_model(ModelName="example-llm-broken")))
    assert code == 1 and "SM_NUM_GPUS='0'" in text and "MAX_TOTAL_TOKENS=1024" in text


def test_moto_describe_training_job_output(aws):
    sm = aws.client("sagemaker", region_name="us-east-1")
    for name, hp in (("example-failed", {"epochs": "0", "learning_rate": "10.0"}),
                     ("example-fixed", {"epochs": "1", "learning_rate": "0.0001"})):
        sm.create_training_job(
            TrainingJobName=name, HyperParameters=hp,
            AlgorithmSpecification={"TrainingImage": "111122223333.dkr.ecr.us-east-1.amazonaws.com/example-train:1",
                                    "TrainingInputMode": "File"},
            RoleArn="arn:aws:iam::123456789012:role/example-sagemaker-role",
            OutputDataConfig={"S3OutputPath": "s3://example-bucket/output"},
            ResourceConfig={"InstanceType": "ml.m5.xlarge", "InstanceCount": 1, "VolumeSizeInGB": 10},
            StoppingCondition={"MaxRuntimeInSeconds": 3600})
    ranges = ["--range", "epochs=[1,100]", "--range", "learning_rate=(0,0.1]"]
    fixed = _as_cli_output(sm.describe_training_job(TrainingJobName="example-fixed"))
    assert run("hyperparameters", "{file}", *ranges, doc=fixed)[0] == 0
    code, text = run("hyperparameters", "{file}", *ranges,
                     doc=_as_cli_output(sm.describe_training_job(TrainingJobName="example-failed")))
    assert code == 1 and "epochs=0 is outside [1,100]" in text
