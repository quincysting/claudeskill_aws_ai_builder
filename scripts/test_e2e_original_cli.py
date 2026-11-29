"""End-to-end CLI tests for the original scripts: each one runs as a subprocess, from this folder, on the
fixture files under fixtures/<script>/, with AWS blocked (no credentials, no config files, no instance
metadata). The tests check the exit code (0 pass, 1 findings, 2 bad input or a failed AWS call) and the key
output lines. Live paths (moto, stubbed boto3 clients, local HTTP servers) are in test_e2e_original_live.py.

dynamodb_state, genai_telemetry, jwt_authorizer and obo_exchange are libraries with no CLI;
firehose_transform is a Lambda handler, so only its import-time setting is run here.

Run: python -m pytest -q test_e2e_original_cli.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIX = Path("fixtures")  # relative: every run uses cwd=HERE
CLIS = ["asl_lint", "create_custom_evaluator", "cypher_guard", "guardrail_checks", "kb_rag", "policy_smoke_test",
        "rrf_fusion", "secure_sm_catalog", "summarize_api"]
BLOCKED = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "GATEWAY_", "AGENT_MODEL_ID"))}
BLOCKED.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               AWS_DEFAULT_REGION="us-east-1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")


def cli(script: str, *args, stdin: str | None = None, **env: str) -> tuple[int, str, str]:
    r = subprocess.run([sys.executable, f"{script}.py", *map(str, args)], cwd=HERE, input=stdin, capture_output=True,
                       text=True, encoding="utf-8", timeout=120, env={**BLOCKED, **env})
    return r.returncode, r.stdout, r.stderr


@pytest.mark.parametrize("script", CLIS)
def test_help_exits_0(script):
    code, out, err = cli(script, "--help")
    assert code == 0, err
    assert "usage" in out.lower()


# ---------- asl_lint ----------
ASL = FIX / "asl_lint"
STAGES = "Train,Create model,Create endpoint configuration,Create endpoint"


def test_asl_lint_clean_pipeline_passes():
    code, out, _ = cli("asl_lint", ASL / "polled_pipeline.json", "--expect", STAGES)
    assert code == 0
    assert out.splitlines() == ["main path: Train -> Create model -> Create endpoint configuration -> Create endpoint "
                                "-> Wait for endpoint -> Describe endpoint -> Endpoint ready? -> Done"]


def test_asl_lint_training_pipeline_findings():
    code, out, _ = cli("asl_lint", ASL / "training_pipeline.json")
    assert code == 1
    assert "- loop without TimeoutSeconds: Wait for training job -> Get training job status" in out
    assert "- Create endpoint: createEndpoint returns when the request is accepted" in out


def test_asl_lint_resultpath_bug_and_order():
    code, out, _ = cli("asl_lint", ASL / "resultpath_bug_pipeline.json", "--expect",
                       "Train,Create endpoint configuration,Create model,Create endpoint")
    assert code == 1
    assert "- order: expected" in out
    assert ("- Create model: reads $['ModelArtifacts']['S3ModelArtifacts'] but Train stored its result under "
            "$.train_step_result") in out


def test_asl_lint_stdin_and_bad_input():
    text = (HERE / ASL / "polled_pipeline.json").read_text(encoding="utf-8")
    assert cli("asl_lint", "-", stdin=text)[0] == 0
    describe_output = json.dumps({"stateMachineArn": "arn:aws:states:us-east-1:111122223333:stateMachine:x",
                                  "definition": text})
    for stdin, phrase in (("{not json", "JSONDecodeError"), (describe_output, "use --query definition")):
        code, out, err = cli("asl_lint", "-", stdin=stdin)
        assert (code, "main path" in out, phrase in err) == (2, False, True), err
    code, _, err = cli("asl_lint", ASL / "missing.json")
    assert code == 2 and err.startswith("error: FileNotFoundError")


# ---------- create_custom_evaluator ----------
CCE = FIX / "create_custom_evaluator"


def test_evaluator_check_passes_and_notes_ground_truth():
    code, out, _ = cli("create_custom_evaluator", "--check", CCE / "concise_reply.json", CCE / "matches_reference.json")
    assert code == 0
    assert "concise_reply.json: OK\n" in out
    assert "matches_reference.json: OK (ground truth: on-demand evaluations only)" in out


def test_evaluator_check_findings():
    code, out, _ = cli("create_custom_evaluator", "--check", CCE / "no_placeholder.json")
    assert code == 1 and "instructions need at least one placeholder" in out
    code, out, _ = cli("create_custom_evaluator", "--check", CCE / "concise_reply.json", "--level", "SESSION")
    assert code == 1 and "not valid at SESSION level" in out
    code, out, _ = cli("create_custom_evaluator", "--check", CCE / "concise_reply.json",
                       AGENT_MODEL_ID="us.amazon.nova-pro-v1:0")
    assert code == 1 and "own model family (amazon.nova)" in out


def test_evaluator_bad_input_and_failed_create():
    code, out, _ = cli("create_custom_evaluator", "--check", CCE / "malformed.json")
    assert code == 2 and "malformed: ratingScale must be an object" in out
    code, _, err = cli("create_custom_evaluator", "--check", CCE / "missing.json")
    assert code == 2 and "unreadable config" in err
    code, _, err = cli("create_custom_evaluator", "--create", CCE / "concise_reply.json")
    assert code == 2 and "--create needs --name" in err
    code, _, err = cli("create_custom_evaluator", "--create", CCE / "concise_reply.json", "--name", "concise_reply")
    assert code == 2 and "CreateEvaluator failed" in err  # no credentials, or an SDK without the operation


# ---------- cypher_guard ----------
def test_cypher_guard_allows_rejects_and_usage():
    assert cli("cypher_guard", "MATCH (n:Entity) RETURN n.name LIMIT 5")[:2] == (0, "allowed\n")
    for query, reason in (("MATCH (n) DETACH DELETE n RETURN n LIMIT 1", "forbidden_clause"),
                          ("MATCH (n) RETURN n", "missing_limit"),
                          ("MATCH (n) RETURN n LIMIT 500", "limit_too_high"),
                          ("MATCH (n) RETURN gds.pageRank(n) LIMIT 5", "forbidden_function")):
        code, out, _ = cli("cypher_guard", query)
        assert (code, f"rejected [{reason}]" in out) == (1, True), out
    for args in ((), ("  ",), ("MATCH (n) RETURN n LIMIT 1", "extra")):
        code, _, err = cli("cypher_guard", *args)
        assert code == 2 and err.startswith("usage:")


# ---------- guardrail_checks and kb_rag: bad arguments, and the AWS call failing ----------
def test_guardrail_checks_bad_arguments_and_no_credentials():
    assert cli("guardrail_checks", "--guardrail-id", "gr-1")[0] == 2  # no texts
    assert cli("guardrail_checks", "--allow", "hi")[0] == 2  # no guardrail id
    code, _, err = cli("guardrail_checks", "--guardrail-id", "gr-1", "--allow", "Guten Morgen")
    assert code == 2 and "guardrail check failed: NoCredentialsError" in err


def test_kb_rag_bad_arguments_and_no_credentials():
    assert cli("kb_rag", "--kb-id", "KB1", "--model", "m")[0] == 2  # no questions
    assert cli("kb_rag", "--kb-id", "KB1", "--model", "m", "--answerable", "q", "--max-tokens", "0")[0] == 2
    for extra in ((), ("--kb-type", "VECTOR")):  # GetKnowledgeBase first, or straight to Retrieve
        code, _, err = cli("kb_rag", "--kb-id", "KB1", "--model", "m", "--answerable", "q", *extra)
        assert code == 2 and "knowledge base check failed: NoCredentialsError" in err


# ---------- policy_smoke_test: offline argument checks (the gateway run is in the live tests) ----------
def test_policy_smoke_test_bad_arguments(tmp_path):
    cases = FIX / "policy_cases.example.json"
    code, _, err = cli("policy_smoke_test", "--url", "http://gw.example.com/mcp", "--cases", cases)
    assert code == 2 and "must be an https gateway URL" in err
    assert cli("policy_smoke_test", "--cases", cases)[0] == 2  # no --url and no GATEWAY_URL
    bad = tmp_path / "cases.json"
    bad.write_text(json.dumps([{"label": "x", "tool": "T___t", "arguments": {}, "expect": "maybe"}]), encoding="utf-8")
    for path in (bad, tmp_path / "none.json"):
        code, _, err = cli("policy_smoke_test", "--url", "https://gw.example.com/mcp", "--cases", path)
        assert code == 2 and "bad cases file" in err


# ---------- rrf_fusion ----------
RRF = FIX / "rrf_fusion"


def test_rrf_fusion_fuses_saved_lists():
    code, out, _ = cli("rrf_fusion", RRF / "bm25_hits.json", RRF / "knn_hits.json", "--top-k", "3")
    assert code == 0
    fused = json.loads(out)
    assert [d["chunk_id"] for d in fused] == ["faq-03", "faq-12", "faq-77"]  # ranks 2+1 beat ranks 1+3
    assert [d["score"] for d in fused] == pytest.approx([1 / 62 + 1 / 61, 1 / 61 + 1 / 63, 1 / 62])
    assert fused[1]["text"] == "Reset a password from the sign-in page."  # first copy seen, not the duplicate
    code, out, _ = cli("rrf_fusion", RRF / "bm25_hits.json", "--top-k", "5")
    assert [d["chunk_id"] for d in json.loads(out)] == ["faq-12", "faq-03", "faq-40"]  # the duplicate costs no rank
    assert json.loads(out)[2]["score"] == pytest.approx(1 / 63)


def test_rrf_fusion_bad_input():
    for args in ((RRF / "missing_key.json",), (RRF / "bm25_hits.json", "--k", "-1"), (RRF / "none.json",)):
        code, out, err = cli("rrf_fusion", *args)
        assert (code, out, err.startswith("error:")) == (2, "", True), err
    assert cli("rrf_fusion")[0] == 2  # no lists: argparse


# ---------- secure_sm_catalog ----------
SSC = FIX / "secure_sm_catalog"
ADMIN = "arn:aws:iam::111122223333:role/Admin"


def test_secure_sm_catalog_generated_policy_audits_clean(tmp_path):
    code, out, err = cli("secure_sm_catalog", "policy", "s3", "--bucket", "example-bucket", "--vpce-id", "vpce-0abc1234",
                         "--exempt-principal-arn", ADMIN)
    assert (code, err) == (0, "")
    policy = tmp_path / "policy.json"
    policy.write_text(out, encoding="utf-8")
    assert cli("secure_sm_catalog", "audit-policy", policy)[:2] == (0, "no aws:SourceVpce problems found\n")
    code, out, err = cli("secure_sm_catalog", "policy", "s3", "--bucket", "example-bucket", "--vpce-id", "vpce-0abc1234")
    assert code == 0 and "locks out admins" in err
    policy.write_text(out, encoding="utf-8")
    code, out, _ = cli("secure_sm_catalog", "audit-policy", policy)
    assert code == 1 and "add an aws:PrincipalArn exemption if you need a way back in" in out


def test_secure_sm_catalog_audits_fixture_policies():
    assert cli("secure_sm_catalog", "audit-policy", SSC / "vpce_only_bucket_policy.json")[0] == 0
    for name in ("s3_bucket_policy_template.json", "get_bucket_policy_output.json"):
        code, out, _ = cli("secure_sm_catalog", "audit-policy", SSC / name)
        assert code == 1, name
        assert "is not a VPC endpoint id (placeholder left in?)" in out
        assert "doesn't block other paths" in out
    code, out, _ = cli("secure_sm_catalog", "audit-policy", SSC / "ecr_repository_policy.json")
    assert code == 1 and "placeholder left in?" in out


def test_secure_sm_catalog_bad_input_and_no_credentials(tmp_path):
    assert cli("secure_sm_catalog", "policy", "s3", "--vpce-id", "vpce-0abc1234")[0] == 2  # no --bucket
    code, _, err = cli("secure_sm_catalog", "policy", "ecr", "--vpce-id", "<PASTE>")
    assert code == 2 and "not VPC endpoint ids" in err
    code, _, err = cli("secure_sm_catalog", "audit-policy", FIX / "policy_cases.example.json")  # JSON, not a policy
    assert code == 2 and "no Statement found" in err
    code, _, err = cli("secure_sm_catalog", "ecr-gaps", "--vpc-id", "vpc-0abc")
    assert code == 2 and "ecr-gaps failed: NoCredentialsError" in err


# ---------- summarize_api: offline failures (post against a running API is in the live tests) ----------
def test_summarize_api_bad_url_and_no_credentials():
    code, _, err = cli("summarize_api", "post", "ftp://example.com/summarize", "text")
    assert code == 2 and "url must start with https:// or http://" in err
    code, _, err = cli("summarize_api", "check-model", "us.amazon.nova-2-lite-v1:0")
    assert code == 2 and "check-model failed: NoCredentialsError" in err
    assert cli("summarize_api")[0] == 2  # no subcommand


# ---------- firehose_transform: the Lambda's import-time setting ----------
@pytest.mark.parametrize("value, ok", [("TRUE", True), ("no", True), ("", True), ("maybe", False)])
def test_firehose_transform_flag_is_checked_at_import(value, ok):
    r = subprocess.run([sys.executable, "-c", "import firehose_transform as f; print(f.EMIT_PARTITION_KEYS)"], cwd=HERE,
                       capture_output=True, text=True, timeout=60, env={**BLOCKED, "EMIT_PARTITION_KEYS": value})
    assert (r.returncode == 0) is ok, r.stderr
    if ok:
        assert r.stdout.strip() == str(value.lower() in ("true", "1", "yes"))
    else:
        assert "ValueError: EMIT_PARTITION_KEYS='maybe'" in r.stderr
