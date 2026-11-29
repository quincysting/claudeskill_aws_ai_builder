"""Self-test for sam_lint.py: a synthetic broken stack (fixtures/sam_lint/broken_stack) plus small inline stacks.

Needs PyYAML (skipped without it). Run: python -m pytest -q test_sam_lint.py
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("yaml")

import sam_lint as lint  # noqa: E402

STACK = Path(__file__).resolve().parent / "fixtures" / "sam_lint" / "broken_stack"
TEMPLATE = STACK / "template.yaml"


def _checks(findings: list[dict]) -> set[tuple[str, str]]:
    return {(f["severity"], f["check"]) for f in findings}


def _run(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = lint.main(list(argv))
    return rc, out.getvalue()


def test_broken_stack_findings():
    findings, machines = lint.lint(TEMPLATE)
    got = _checks(findings)
    expected = {
        ("HIGH", "api.no_auth"), ("HIGH", "api.sqs_body_not_urlencoded"), ("HIGH", "lambda.sqs_first_record_only"),
        ("HIGH", "python.undefined_name"), ("MEDIUM", "api.errors_masked"), ("MEDIUM", "asl.no_catch"),
        ("MEDIUM", "lambda.env_mismatch"), ("MEDIUM", "sns.no_subscription"), ("MEDIUM", "sqs.no_dlq"),
        ("LOW", "lambda.env_unused"), ("INFO", "threshold.duplicated"),
    }
    assert got == expected, got ^ expected
    undefined = sorted(f["message"].split("'")[1] for f in findings if f["check"] == "python.undefined_name")
    assert undefined == ["app_id"]
    assert list(machines) == ["NotifyStateMachine"]


def test_simulation_routes_by_threshold():
    _, machines = lint.lint(TEMPLATE)  # the gate is neutral_score < 0.9
    assert lint.simulate(machines, {"neutral_score": 0.77}) == ["NotifyStateMachine:IsValidNotice -> Notify reviewer"]
    assert lint.simulate(machines, {"neutral_score": 0.95}) == ["NotifyStateMachine:IsValidNotice -> Send"]
    assert lint.simulate(machines, {"other": 1}) == [
        "NotifyStateMachine:IsValidNotice -> <undetermined: variable not supplied or rule type not simulated>"]


def test_threshold_changed_in_one_place_only_is_drift():
    with tempfile.TemporaryDirectory() as d:
        stack = Path(d, "stack")
        shutil.copytree(STACK, stack)
        code = stack / "src" / "score" / "app.py"
        code.write_text(code.read_text(encoding="utf-8").replace("< 0.9", "< 0.5"), encoding="utf-8")
        findings, _ = lint.lint(stack / "template.yaml")  # code says 0.5, ASL still 0.9
    drift = [f for f in findings if f["check"] == "threshold.drift"]
    assert len(drift) == 1 and drift[0]["severity"] == "HIGH"
    assert "< 0.9" in drift[0]["message"] and "< 0.5" in drift[0]["message"]


FIXED_TEMPLATE = """
Transform: AWS::Serverless-2016-10-31
Globals:
  Function:
    Handler: app.lambda_handler
Resources:
  Api:
    Type: AWS::Serverless::Api
    Properties:
      Auth: {DefaultAuthorizer: Cognito}
      DefinitionBody:
        paths:
          /notice:
            post:
              x-amazon-apigateway-integration:
                type: aws
                uri: !Sub "arn:aws:apigateway:${AWS::Region}:sqs:path/${AWS::AccountId}/Q"
                requestTemplates:
                  application/json: "Action=SendMessage&MessageBody=$util.urlEncode($input.body)"
                responses:
                  "4\\\\d{2}": {statusCode: "400"}
                  default: {statusCode: "200"}
  Q:
    Type: AWS::SQS::Queue
    Properties:
      RedrivePolicy: {deadLetterTargetArn: !GetAtt Dlq.Arn, maxReceiveCount: 5}
  Dlq:
    Type: AWS::SQS::Queue
    Properties: {RedriveAllowPolicy: {redrivePermission: allowAll}}
  Topic:
    Type: AWS::SNS::Topic
  Sub:
    Type: AWS::SNS::Subscription
    Properties: {TopicArn: !Ref Topic, Protocol: email, Endpoint: ops@example.com}
  Fn:
    Type: AWS::Serverless::Function
    Properties:
      CodeUri: fn
      Environment: {Variables: {SM_ARN: !Ref Sm, CALLER_ID: x}}
      Events: {S: {Type: SQS, Properties: {Queue: !GetAtt Q.Arn, BatchSize: 10}}}
  Sm:
    Type: AWS::Serverless::StateMachine
    Properties:
      Definition:
        StartAt: T
        States:
          T: {Type: Task, Resource: "arn:aws:states:::lambda:invoke", Catch: [{ErrorEquals: [States.ALL], Next: F}], End: true}
          F: {Type: Fail}
"""

FIXED_CODE = """
import json, os
import boto3
sfn = boto3.client("stepfunctions")
SM_ARN = os.environ["SM_ARN"]
caller_id = os.environ.get("CALLER_ID")

def lambda_handler(event, context):
    failures = []
    for record in event["Records"]:
        try:
            sfn.start_execution(stateMachineArn=SM_ARN, input=record["body"])
        except Exception:
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures, "caller": caller_id}
"""


def test_fixed_stack_is_clean():
    with tempfile.TemporaryDirectory() as d:
        Path(d, "template.yaml").write_text(FIXED_TEMPLATE, encoding="utf-8")
        Path(d, "fn").mkdir()
        Path(d, "fn", "app.py").write_text(FIXED_CODE, encoding="utf-8")
        findings, _ = lint.lint(Path(d, "template.yaml"))
    assert findings == [], findings


def test_code_checks_units():
    tree = ast.parse("from x import *\nprint(y)")
    assert lint.undefined_names(tree) == {}  # star import: cannot know, stay quiet
    tree = ast.parse("def f(a):\n    try:\n        pass\n    except E as e:\n        return e, a, zz\n")
    assert lint.undefined_names(tree) == {"E": 4, "zz": 5}
    tree = ast.parse("recs = event['Records']\nbody = recs[0]['body']\n")
    assert lint._records_first_index(tree) == 2
    tree = ast.parse("for r in event['Records']:\n    print(r['body'][0])\n")
    assert lint._records_first_index(tree) is None
    gates = lint.python_gates(ast.parse("if s['neutral_score'] >= 0.9: pass\nif flag == True: pass\nif n < 3: pass"))
    assert gates == [("neutral_score", ">=", 0.9, 1), ("n", "<", 3.0, 3)]


def test_choice_combinators():
    machines = {"M": {"States": {"C": {"Type": "Choice", "Default": "D", "Choices": [
        {"And": [{"Variable": "$.a", "NumericGreaterThan": 1}, {"Not": {"Variable": "$.b", "NumericEquals": 0}}],
         "Next": "Both"},
        {"Or": [{"Variable": "$.a", "NumericLessThanEquals": 0}, {"Variable": "$.c", "BooleanEquals": True}],
         "Next": "Either"}]}}}}
    assert lint.simulate(machines, {"a": 2, "b": 1}) == ["M:C -> Both"]
    assert lint.simulate(machines, {"a": 2, "b": 0, "c": True}) == ["M:C -> Either"]
    assert lint.simulate(machines, {"a": 0.5, "b": 0, "c": 1}) == ["M:C -> D"]  # a number never matches BooleanEquals


def _lint_text(template: str, files: dict[str, str] | None = None) -> list[dict]:
    with tempfile.TemporaryDirectory() as d:
        Path(d, "template.yaml").write_text(template, encoding="utf-8")
        for rel, text in (files or {}).items():
            Path(d, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(d, rel).write_text(text, encoding="utf-8")
        return lint.lint(Path(d, "template.yaml"))[0]


def test_review_round1_false_positives_and_odd_templates():
    # DLQ itself, SNS event subscription, Fn::If environment, runtime vars, environ writes, `from os import environ`
    findings = _lint_text("""
Resources:
  Q: {Type: AWS::SQS::Queue, Properties: {RedrivePolicy: {deadLetterTargetArn: !GetAtt Dlq.Arn, maxReceiveCount: 3}}}
  Dlq: {Type: AWS::SQS::Queue}
  T: {Type: AWS::SNS::Topic}
  Fn:
    Type: AWS::Serverless::Function
    Properties:
      CodeUri: fn
      Handler: app.handler
      Environment: !If [IsProd, {Variables: {X: '1'}}, {Variables: {X: '2'}}]
      Events: {E: {Type: SNS, Properties: {Topic: !Ref T}}}
  Fn2:
    Type: AWS::Serverless::Function
    Properties: {CodeUri: fn2, Handler: app.handler, Environment: {Variables: {A: '1'}}}
""", {"fn/app.py": "import os\ndef handler(e, c):\n    return os.environ['X'], __spec__\n",
      "fn2/app.py": "import os\nfrom os import environ\nos.environ['NEW'] = '1'\n"
                    "def handler(e, c):\n    return environ['A'], os.environ['AWS_SESSION_TOKEN'], os.environ['LANG']\n"})
    assert findings == [], findings


def test_review_round1_misses_now_caught():
    findings = _lint_text("""
Resources:
  Q: {Type: AWS::SQS::Queue, Properties: {RedrivePolicy: {deadLetterTargetArn: !GetAtt D.Arn}}}
  D: {Type: AWS::SQS::Queue}
  Fn:
    Type: AWS::Serverless::Function
    Properties:
      CodeUri: fn
      Handler: app.handler
      Events: {Post: {Type: Api, Properties: {Path: /send, Method: post}}}
  Esm: {Type: AWS::Lambda::EventSourceMapping, Properties: {FunctionName: !Ref Fn, EventSourceArn: !GetAtt Q.Arn, BatchSize: 5}}
""", {"fn/app.py": "def handler(e, c):\n    rs = e.get('Records', [])\n    return rs[0]\n"})
    got = {(f["severity"], f["check"]) for f in findings}
    assert got == {("HIGH", "api.no_auth"), ("HIGH", "lambda.sqs_first_record_only")}, findings


def test_review_round1_crash_inputs_exit_2_or_degrade():
    # list Events and !Ref BatchSize degrade gracefully; non-UTF-8 template is exit 2, not a traceback/exit 1
    findings = _lint_text("""
Resources:
  Fn:
    Type: AWS::Serverless::Function
    Properties:
      CodeUri: {Bucket: b, Key: k}
      Handler: app.h
      Events: [{Type: SQS, Properties: {BatchSize: !Ref P}}]
  Weird: {Type: AWS::SQS::Queue, Properties: "oops"}
  Sm: {Type: AWS::Serverless::StateMachine, Properties: {DefinitionUri: sm.json}}
""", {"sm.json": '{"StartAt":"C","States":{"C":{"Type":"Choice","Choices":[{"Variable":"$.s",'
                 '"NumericLessThan":${Thr},"Next":"X"}],"Default":"X"},"X":{"Type":"Succeed"}}}'})
    got = {f["check"] for f in findings}
    assert "lambda.not_parsed" in got and "sqs.no_dlq" in got and "asl.not_parsed" not in got
    with tempfile.TemporaryDirectory() as d:
        bad = Path(d, "t.yaml")
        bad.write_bytes(b"Resources: {\xff\xfe}")
        assert _run(str(bad))[0] == 2


def test_review_round1_threshold_needs_link_and_simulation_semantics():
    # code `count < 100` in a function the machine never invokes: no HIGH drift
    findings = _lint_text("""
Resources:
  Fn: {Type: AWS::Serverless::Function, Properties: {CodeUri: fn, Handler: app.h}}
  Other: {Type: AWS::Serverless::Function, Properties: {CodeUri: other, Handler: app.h}}
  Sm:
    Type: AWS::Serverless::StateMachine
    Properties:
      DefinitionSubstitutions: {F: !GetAtt Fn.Arn}
      Definition:
        StartAt: C
        States:
          C: {Type: Choice, Choices: [{Variable: $.count, NumericLessThan: 3, Next: X}], Default: X}
          X: {Type: Succeed}
""", {"fn/app.py": "def h(e, c):\n    return 1\n", "other/app.py": "def h(e, c):\n    return e['count'] < 100\n"})
    assert not [f for f in findings if f["check"].startswith("threshold")], findings
    rule_and = {"And": [{"Variable": "$.s", "NumericLessThan": 0.5}, {"Variable": "$.t", "StringEquals": "x"}]}
    assert lint._rule_matches(rule_and, {"s": 0.9}) is False          # a definite False decides an And
    assert lint._rule_matches({"Variable": "$.x", "IsPresent": False}, {}) is None   # unsupplied = unknown
    assert lint._rule_matches({"Variable": "$.x", "IsPresent": True}, {"x": 1}) is True
    assert lint._rule_matches({"Variable": "$.s", "NumericLessThanPath": "$.lim"}, {"s": 1, "lim": 2}) is True
    assert lint._rule_matches({"Variable": "$.s", "BooleanEquals": True}, {"s": 1.0}) is False
    assert lint._rule_matches({"Variable": "$.a.score", "NumericGreaterThan": 1}, {"a.score": 2, "score": 0}) is True


def test_review_round2_regressions():
    # ${Thr} placeholder must not become 0 (false drift); Globals.Api.Auth covers explicit Api; VTL #set urlEncode ok;
    # env_mismatch fires even when the key actually read is not configured
    findings = _lint_text("""
Globals: {Api: {Auth: {DefaultAuthorizer: Cog}}}
Resources:
  Api:
    Type: AWS::Serverless::Api
    Properties:
      DefinitionBody:
        paths:
          /x:
            post:
              x-amazon-apigateway-integration:
                type: aws_proxy
                uri: !Sub "arn:aws:apigateway:${AWS::Region}:sqs:path/${AWS::AccountId}/Q"
                requestTemplates:
                  application/json: "#set($b=$util.urlEncode($input.body))Action=SendMessage&MessageBody=$b"
  F:
    Type: AWS::Serverless::Function
    Properties: {CodeUri: f, Handler: app.h, Environment: {Variables: {CALLER_ID: '1'}}}
  Sm:
    Type: AWS::Serverless::StateMachine
    Properties: {DefinitionUri: sm.json, DefinitionSubstitutions: {Thr: 0.5, Fn: !GetAtt F.Arn}}
""", {"f/app.py": "import os\ncaller_id = os.environ.get('ORIG_NUMBER')\ndef h(e, c):\n    return e['neutral_score'] < 0.5\n",
      "sm.json": '{"StartAt":"C","States":{"C":{"Type":"Choice","Choices":[{"Variable":"$.neutral_score",'
                 '"NumericLessThan":${Thr},"Next":"X"}],"Default":"X"},"X":{"Type":"Task","Resource":"${Fn}",'
                 '"Catch":[{"ErrorEquals":["States.ALL"],"Next":"Y"}],"End":true},"Y":{"Type":"Fail"}}}'})
    got = {(f["severity"], f["check"]) for f in findings}
    assert got == {("MEDIUM", "lambda.env_mismatch"), ("LOW", "lambda.env_unused")}, findings


def test_cli_exit_codes_and_json():
    rc, out = _run(str(TEMPLATE), "--json", "--simulate", "neutral_score=0.5")
    data = json.loads(out)
    assert rc == 1 and data["simulation"] == ["NotifyStateMachine:IsValidNotice -> Notify reviewer"]
    assert any(f["check"] == "api.no_auth" for f in data["findings"])
    with tempfile.TemporaryDirectory() as d:
        bad = Path(d, "t.yaml")
        bad.write_text("just: text" + chr(10), encoding="utf-8")
        assert _run(str(bad))[0] == 2
        for args in ([str(Path(d, "missing.yaml"))], [str(bad), "--simulate", "x"], [str(bad), "--simulate", "x=abc"],
                     [str(bad), "--simulate", "x=nan"], [str(bad), "--simulate", "x="]):
            with pytest.raises(SystemExit) as exc:
                _run(*args)
            assert exc.value.code == 2


def test_missing_pyyaml_is_exit_2(monkeypatch):
    monkeypatch.setattr(lint, "yaml", None)
    assert _run(str(TEMPLATE))[0] == 2


# ---------- end to end
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "sam_lint.py"
FIX = SCRIPT.parent / "fixtures" / "sam_lint"


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=SCRIPT.parent, capture_output=True, text=True,
                          timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def test_e2e_cli_clean_broken_and_bad_template():
    clean = _cli(str(FIX / "clean_stack" / "template.yaml"))
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "summary: HIGH=0, MEDIUM=0, LOW=0, INFO=0" in clean.stdout
    broken = _cli(str(FIX / "broken_stack" / "template.yaml"), "--simulate", "neutral_score=0.77")
    assert broken.returncode == 1
    assert "api.sqs_body_not_urlencoded" in broken.stdout and "lambda.sqs_first_record_only" in broken.stdout
    assert "SIM    NotifyStateMachine:IsValidNotice -> Notify reviewer" in broken.stdout
    bad = _cli(str(FIX / "not_a_template.yaml"))
    assert bad.returncode == 2 and "no Resources map" in bad.stderr


# ---------- review fixes
def test_any_method_in_definition_body_is_auth_checked():
    findings = _lint_text("""
Resources:
  Api:
    Type: AWS::Serverless::Api
    Properties:
      StageName: v1
      DefinitionBody:
        paths:
          /{proxy+}:
            x-amazon-apigateway-any-method:
              x-amazon-apigateway-integration: {type: aws_proxy, httpMethod: POST, uri: "arn:aws:apigateway:r:lambda:path/fn"}
""")
    assert [(f["check"], f["where"]) for f in findings] == [("api.no_auth", "Api ANY /{proxy+}")]


def test_anonymous_and_api_key_only_security_are_not_authorizers():
    findings = _lint_text("""
Resources:
  Api:
    Type: AWS::Serverless::Api
    Properties:
      StageName: v1
      DefinitionBody:
        security: [{}]
        components: {securitySchemes: {api_key: {type: apiKey, name: x-api-key, in: header},
                                        pool: {type: apiKey, name: Authorization, in: header,
                                               x-amazon-apigateway-authtype: cognito_user_pools}}}
        paths:
          /items: {post: {}}
          /orders: {post: {security: [{}]}}
          /keys: {post: {security: [{api_key: []}]}}
          /either: {post: {security: [{pool: []}, {}]}}
          /safe: {post: {security: [{pool: []}]}}
          /sam: {post: {security: [{MyAuth: []}]}}
""")
    flagged = sorted(f["where"] for f in findings if f["check"] == "api.no_auth")
    assert flagged == ["Api POST /either", "Api POST /items", "Api POST /keys", "Api POST /orders"]


def test_included_definition_body_is_reported_not_parsed():
    findings = _lint_text("""
Resources:
  Api:
    Type: AWS::Serverless::Api
    Properties:
      StageName: v1
      DefinitionBody:
        Fn::Transform: {Name: AWS::Include, Parameters: {Location: ./openapi.yaml}}
""")
    assert [(f["severity"], f["check"]) for f in findings] == [("LOW", "api.not_parsed")]


@pytest.mark.parametrize("rule", ['{Not: "oops", Next: D}', "{And: 5, Next: D}", '{Or: ["x"], Next: D}'])
def test_malformed_choice_rules_never_crash_simulate(rule, tmp_path):
    t = tmp_path / "t.yaml"
    t.write_text("Resources:\n  SM:\n    Type: AWS::Serverless::StateMachine\n    Properties:\n      Definition:\n"
                 "        StartAt: C\n        States:\n"
                 f"          C: {{Type: Choice, Choices: [{rule}], Default: D}}\n          D: {{Type: Succeed}}\n",
                 encoding="utf-8")
    rc, out = _run(str(t), "--simulate", "x=1")
    assert rc == 0 and "undetermined" in out
