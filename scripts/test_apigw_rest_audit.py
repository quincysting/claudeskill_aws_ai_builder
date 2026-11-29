"""Self-test for apigw_rest_audit.py: synthetic exports plus a sanitized fixture set
(fixtures/apigw_rest_audit) with the shape that showed the gaps. No AWS needed.

Run: python -m pytest -q test_apigw_rest_audit.py
"""
import contextlib
import io
import json
import os
import tempfile

import apigw_rest_audit as a

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures", "apigw_rest_audit")
SIGV4 = {"sigv4": {"type": "apiKey", "name": "Authorization", "in": "header", "x-amazon-apigateway-authtype": "awsSigv4"}}
APIKEY = {"api_key": {"type": "apiKey", "name": "x-api-key", "in": "header"}}
COGNITO = {"pool": {"type": "apiKey", "name": "Authorization", "in": "header",
                    "x-amazon-apigateway-authtype": "cognito_user_pools"}}
CUSTOM = {"lam": {"type": "apiKey", "name": "Authorization", "in": "header", "x-amazon-apigateway-authtype": "custom",
                  "x-amazon-apigateway-authorizer": {"type": "request"}}}


def integ(fn="Fn", kind="aws_proxy", uri=None):
    return {"type": kind, "httpMethod": "POST",
            "uri": uri or f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/"
                          f"arn:aws:lambda:us-east-1:111122223333:function:{fn}/invocations"}


def oas(paths, schemes=None, **top):
    return {"openapi": "3.0.1", "paths": paths, "components": {"securitySchemes": schemes or {}}, **top}


def checks(findings):
    return {(f.severity, f.check, f.where) for f in findings}


def kinds(findings):
    return {(f.severity, f.check) for f in findings}


def run_cli(argv, session=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = a.main(argv, session=session)
    return code, out.getvalue(), err.getvalue()


def fix(name):
    return os.path.join(FIX, name)


def test_fixture_open_collection_next_to_iam_items():
    doc, stage, api, acl = (a.load_json(fix(n)) for n in
                            ("openapi_export.json", "stage.json", "rest_api.json", "web_acl.json"))
    got = checks(a.audit(doc, stage, api, acl))
    assert ("HIGH", "auth.inconsistent", "GET /items") in got                 # open collection next to IAM items
    assert ("WARN", "validation.none", "PUT /items/{id}") in got
    assert ("WARN", "integration.shared_backend", "ItemsFunction") in got
    assert {("WARN", "tls.min_version", "api"), ("WARN", "stage.no_access_logs", "stage v1"),
            ("WARN", "stage.no_throttle", "stage v1"), ("INFO", "stage.no_tracing", "stage v1"),
            ("INFO", "execute_api.enabled", "api example-accounts-api"),
            ("WARN", "waf.no_rate_limit", "web-acl example-acl"), ("INFO", "waf.no_baseline", "web-acl example-acl")} <= got
    assert not any(c == "stage.no_waf" for _, c, _ in got)                    # a web ACL is attached
    assert not any(w in ("GET /items/{id}", "PUT /items/{id}") and c.startswith("auth.") for _, c, w in got)
    code, out, _ = run_cli(["--export", fix("openapi_export.json"), "--stage", fix("stage.json")])
    assert code == 1 and "auth.inconsistent" in out


def test_authorizer_on_options_is_flagged():
    doc = oas({"/x": {"options": {"security": [{"pool": []}]}, "get": {"security": [{"pool": []}]}}}, COGNITO)
    assert kinds(a.audit_methods(a.load_methods(doc), doc)) == {("WARN", "auth.options_authorizer")}
    open_options = oas({"/x": {"options": {}, "get": {"security": [{"pool": []}]}}}, COGNITO)
    assert a.audit_methods(a.load_methods(open_options), open_options) == []


def test_auth_resolution():
    k = {"sigv4": "iam", "api_key": "api_key", "pool": "cognito"}
    assert a.method_auth({}, None, k) == "none"
    assert a.method_auth({}, [{"sigv4": []}], k) == "iam"                     # inherited top-level security
    assert a.method_auth({"security": []}, [{"sigv4": []}], k) == "none"     # explicit override to anonymous
    assert a.method_auth({"security": [{"sigv4": []}, {}]}, None, k) == "none"   # {} alternative = anonymous
    assert a.method_auth({"security": [{"api_key": []}]}, None, k) == "api_key"
    assert a.method_auth({"security": [{"api_key": [], "sigv4": []}]}, None, k) == "iam"
    assert a.method_auth({"security": [{"pool": []}, {"api_key": []}]}, None, k) == "api_key"   # weakest wins
    assert a.method_auth({"security": [{"ghost": []}]}, None, k) == "unknown"
    assert [a.scheme_kind(s) for s in (*SIGV4.values(), *APIKEY.values(), *COGNITO.values(), *CUSTOM.values())] \
        == ["iam", "api_key", "cognito", "lambda"]
    swagger = {"swagger": "2.0", "securityDefinitions": CUSTOM,
               "paths": {"/x": {"x-amazon-apigateway-any-method": {"security": [{"lam": []}]}}}}
    assert [(m.verb, m.auth) for m in a.load_methods(swagger)] == [("ANY", "lambda")]


def test_family_relation():
    assert a.family("/items/{id}") == "/items" and a.family("/{proxy+}") == "/"
    assert a.related("/items", "/items/{id}") and not a.related("/v1", "/v1/accounts/{id}")
    assert not a.related("/health", "/items") and not a.related("/", "/items")
    assert not a.related("/item", "/items/{id}")                              # prefix of a word is not a parent


def test_method_findings():
    doc = oas({
        "/health": {"get": {}},
        "/public/rates": {"get": {}},
        "/items": {"get": {}, "post": {"security": [{"api_key": []}]}, "options": {}},
        "/items/{id}": {"get": {"security": [{"sigv4": []}]},
                        "put": {"security": [{"sigv4": []}], "x-amazon-apigateway-request-validator": "all",
                                "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}}}},
        "/admin": {"delete": {}},
    }, {**SIGV4, **APIKEY}, **{"x-amazon-apigateway-request-validators": {"all": {"validateRequestBody": True}}})
    got = checks(a.audit_methods(a.load_methods(doc), doc, ["/public/*"]))
    assert got == {("WARN", "auth.none", "GET /health"),
                   ("INFO", "auth.public_allowlisted", "GET /public/rates"),
                   ("HIGH", "auth.inconsistent", "GET /items"),
                   ("HIGH", "auth.api_key_only_write", "POST /items"),
                   ("WARN", "validation.none", "POST /items"),
                   ("HIGH", "auth.none_write", "DELETE /admin")}            # OPTIONS preflight ignored
    assert ("WARN", "auth.none", "DELETE /x") not in got
    # bare path patterns never allow-list writes; params-only validators do not check the body
    w = oas({"/x": {"delete": {}}})
    assert kinds(a.audit_methods(a.load_methods(w), w, ["/x"])) == {("HIGH", "auth.none_write")}
    shop = oas({"/products": {"get": {}, "post": {"security": [{"sigv4": []}]}}}, SIGV4)
    assert ("HIGH", "auth.inconsistent") not in kinds(a.audit_methods(a.load_methods(shop), shop))
    doc["x-amazon-apigateway-request-validators"]["all"] = {"validateRequestParameters": True}
    assert ("WARN", "validation.none", "PUT /items/{id}") in checks(a.audit_methods(a.load_methods(doc), doc))


def test_integrations():
    doc = oas({"/a": {"get": {"x-amazon-apigateway-integration": integ("Shared")}},
               "/a/{id}": {"get": {"security": [{"sigv4": []}], "x-amazon-apigateway-integration": integ("Shared")}},
               "/b": {"get": {"security": [{"sigv4": []}],
                              "x-amazon-apigateway-integration": integ(kind="http_proxy", uri="http://legacy.internal/b")}}},
              SIGV4)
    got = checks(a.audit_integrations(a.load_methods(doc)))
    assert got == {("WARN", "integration.shared_backend", "Shared"), ("WARN", "integration.plain_http", "GET /b")}
    bare = oas({"/a": {"get": {"security": [{"sigv4": []}]}}}, SIGV4)
    assert kinds(a.audit_integrations(a.load_methods(bare))) == {("INFO", "export.no_integrations")}


def test_stage_and_api():
    good = {"stageName": "prod", "webAclArn": "arn:x", "tracingEnabled": True,
            "accessLogSettings": {"destinationArn": "arn:aws:logs:x"},
            "methodSettings": {"*/*": {"throttlingRateLimit": 200.0, "throttlingBurstLimit": 100}}}
    assert a.audit_stage(good) == []
    bad = {"stageName": "v1", "methodSettings": {
        "*/*": {"dataTraceEnabled": True, "throttlingRateLimit": 10000.0},     # = account default: not a throttle
        "items/GET": {"cachingEnabled": True, "cacheDataEncrypted": False}}}
    assert kinds(a.audit_stage(bad)) == {("HIGH", "stage.no_waf"), ("WARN", "stage.no_access_logs"),
                                         ("HIGH", "stage.data_trace"), ("WARN", "stage.cache_unencrypted"),
                                         ("WARN", "stage.no_throttle"), ("INFO", "stage.no_tracing")}
    assert ("INFO", "stage.no_waf") in kinds(a.audit_stage({"stageName": "p"}, ["PRIVATE"]))
    assert kinds(a.audit_tls("TLS_1_0")) == {("WARN", "tls.min_version")} and a.audit_tls("TLS_1_2") == []
    assert a.audit_rest_api({"disableExecuteApiEndpoint": True}) == []


def test_web_acl():
    def mrg(name, count=False, overrides=()):
        return {"Name": name, "Statement": {"ManagedRuleGroupStatement": {
            "VendorName": "AWS", "Name": name,
            "RuleActionOverrides": [{"Name": o, "ActionToUse": {"Count": {}}} for o in overrides]}},
            "OverrideAction": {"Count": {}} if count else {"None": {}}}
    sqli_iprep = {"WebACL": {"Name": "example-acl", "DefaultAction": {"Allow": {}},
                      "Rules": [mrg("AWSManagedRulesSQLiRuleSet"), mrg("AWSManagedRulesAmazonIpReputationList")]}}
    assert kinds(a.audit_web_acl(sqli_iprep)) == {("WARN", "waf.no_rate_limit"), ("INFO", "waf.no_baseline")}
    monitor = {"Name": "m", "DefaultAction": {"Allow": {}},
               "Rules": [mrg("AWSManagedRulesCommonRuleSet", count=True, overrides=["SizeRestrictions_BODY"])]}
    assert {("HIGH", "waf.monitor_only"), ("WARN", "waf.count_mode"), ("INFO", "waf.rule_overrides")} \
        <= kinds(a.audit_web_acl(monitor))
    rate = {"Name": "r", "DefaultAction": {"Allow": {}}, "Rules": [
        mrg("AWSManagedRulesCommonRuleSet"), mrg("AWSManagedRulesAmazonIpReputationList"),
        {"Name": "rate", "Statement": {"RateBasedStatement": {"Limit": 500}}, "Action": {"Block": {}}}]}
    assert a.audit_web_acl(rate) == []
    assert kinds(a.audit_web_acl({"Name": "e", "DefaultAction": {"Allow": {}}, "Rules": []})) == {("HIGH", "waf.no_rules")}
    assert a.audit_web_acl({}) == []                                           # get-web-acl-for-resource: none attached
    try:
        a.audit_web_acl({"Stage": "v1"})                                       # wrong file passed as --web-acl
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_review_round_waf_and_throttle():
    allow_count = {"Name": "x", "DefaultAction": {"Allow": {}}, "Rules": [
        {"Name": "ok", "Statement": {"ByteMatchStatement": {}}, "Action": {"Allow": {}}},
        {"Name": "rate", "Statement": {"RateBasedStatement": {"Limit": 100}}, "Action": {"Count": {}}}]}
    assert {("HIGH", "waf.monitor_only"), ("WARN", "waf.allow_rule"), ("WARN", "waf.count_mode"),
            ("WARN", "waf.no_rate_limit")} <= kinds(a.audit_web_acl(allow_count))
    ref = {"Name": "c", "DefaultAction": {"Allow": {}}, "Rules": [
        {"Name": "mine", "Statement": {"RuleGroupReferenceStatement": {"ARN": "arn:x"}}, "OverrideAction": {"None": {}}}]}
    assert ("INFO", "waf.no_rate_limit") in kinds(a.audit_web_acl(ref))
    real_default = {"stageName": "v1", "methodSettings": {"*/*": {"throttlingBurstLimit": 5000, "throttlingRateLimit": 10000.0}}}
    assert ("WARN", "stage.no_throttle") in kinds(a.audit_stage(real_default))
    one = {"stageName": "v1", "methodSettings": {"~1x/GET": {"throttlingRateLimit": 5}}}
    assert ("INFO", "stage.partial_throttle") in kinds(a.audit_stage(one))


def test_review_round_two_edges():
    assert not a.related("/", "/{proxy+}") and a.related("/", "/")
    empty = {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Empty"}}}}}
    assert not a._has_body_schema(empty) and not a._has_body_schema({"requestBody": {"content": {"a/b": {"schema": {}}}}})
    doc = oas({"/x": {"get": {"security": [{"sigv4": []}]}}}, SIGV4)
    stage = {"stageName": "v1", "webAclArn": "arn:x"}
    assert ("INFO", "waf.not_checked") in kinds(a.audit(doc, stage, None, {}))          # empty --web-acl file


def test_cli_inputs_and_exit_codes():
    doc = oas({"/items/{id}": {"get": {"security": [{"sigv4": []}], "x-amazon-apigateway-integration": integ()}}}, SIGV4)
    stage = {"stageName": "v1", "webAclArn": "arn:x", "tracingEnabled": True,
             "accessLogSettings": {"destinationArn": "arn:x"}, "methodSettings": {"*/*": {"throttlingRateLimit": 50}}}
    with tempfile.TemporaryDirectory() as d:
        p = lambda n: os.path.join(d, n)  # noqa: E731
        with open(p("oas.json"), "w", encoding="utf-16") as fh:               # PowerShell 5.1 `>` output
            json.dump(doc, fh)
        with open(p("stage.json"), "w", encoding="utf-8-sig") as fh:
            json.dump(stage, fh)
        assert run_cli(["--export", p("oas.json"), "--stage", p("stage.json")])[0] == 0
        code, out, _ = run_cli(["--export", p("oas.json"), "--stage", p("stage.json"), "--fail-on", "INFO", "--json"])
        assert code == 1 and {f["check"] for f in json.loads(out)} == {"waf.not_checked"}
        code, out, _ = run_cli(["--export", p("oas.json"), "--fail-on", "INFO", "--json"])
        assert code == 1 and {f["check"] for f in json.loads(out)} == {"stage.not_checked"}
        with open(p("bad.json"), "w") as fh:
            fh.write("{not json")
        assert run_cli(["--export", p("bad.json")])[0] == 2
        with open(p("nopaths.json"), "w") as fh:
            json.dump({"openapi": "3.0.1"}, fh)
        code, _, err = run_cli(["--export", p("nopaths.json")])
        assert code == 2 and "paths" in err
        code, _, err = run_cli(["--export", p("oas.json"), "--stage", p("oas.json")])   # wrong file as --stage
        assert code == 2 and "get-stage" in err
        assert run_cli(["--export", p("missing.json")])[0] == 2
        assert run_cli([])[0] == 2
        assert run_cli(["--rest-api-id", "abc"])[0] == 2                     # needs --stage-name


def test_fetch_live_with_stub_session():
    doc = oas({"/x": {"get": {"security": [{"sigv4": []}]}}}, SIGV4)
    calls = []

    class Body:
        def read(self):
            return json.dumps(doc).encode()

    class Client:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, op):
            def call(**kw):
                calls.append((self.name, op, kw))
                return {"get_export": {"body": Body()},
                        "get_stage": {"stageName": "v1", "webAclArn": "arn:acl", "ResponseMetadata": {}},
                        "get_rest_api": {"id": "abc", "securityPolicy": "TLS_1_2"},
                        "get_web_acl_for_resource": {"WebACL": {"Name": "w", "DefaultAction": {"Allow": {}}, "Rules": []}},
                        }[op]
            return call

    class Session:
        region_name = None

        def client(self, name, region_name=None):
            return Client(name)

    got_doc, stage, api, acl = a.fetch_live("abc", "v1", "eu-west-1", session=Session())
    assert acl is not None and acl["WebACL"]["Name"] == "w"
    assert got_doc == doc and "ResponseMetadata" not in stage
    export_kw = [kw for _, op, kw in calls if op == "get_export"][0]
    assert export_kw["parameters"] == {"extensions": "apigateway"} and export_kw["exportType"] == "oas30"
    waf_kw = [kw for _, op, kw in calls if op == "get_web_acl_for_resource"][0]
    assert waf_kw["ResourceArn"] == "arn:aws:apigateway:eu-west-1::/restapis/abc/stages/v1"
    assert ("HIGH", "waf.no_rules") in kinds(a.audit(got_doc, stage, api, acl))
    try:
        a.fetch_live("abc", "v1", None, session=Session())
        raise AssertionError("expected ValueError without a region")
    except ValueError:
        pass
    code, out, _ = run_cli(["--rest-api-id", "abc", "--stage-name", "v1", "--region", "eu-west-1", "--json"],
                           session=Session())
    assert code == 1 and "waf.no_rules" in out                                # live mode through the CLI


# ---------------------------------------------------------------- end to end
import subprocess  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402

SCRIPT = os.path.join(HERE, "apigw_rest_audit.py")
NO_AWS = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
NO_AWS.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
              PYTHONDONTWRITEBYTECODE="1")


def cli(*args):
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=NO_AWS, capture_output=True, text=True,
                          timeout=60)


def test_e2e_cli_clean_findings_and_bad_input():
    clean = cli("--export", fix("clean_export.json"), "--stage", fix("clean_stage.json"))
    assert clean.returncode == 0, clean.stderr
    assert "summary: 0 HIGH, 0 WARN" in clean.stdout
    broken = cli("--export", fix("openapi_export.json"), "--stage", fix("stage.json"), "--rest-api", fix("rest_api.json"),
                 "--web-acl", fix("web_acl.json"))
    assert broken.returncode == 1
    assert "HIGH  auth.inconsistent" in broken.stdout and "tls.min_version" in broken.stdout
    as_json = cli("--export", fix("openapi_export.json"), "--json", "--fail-on", "WARN")
    assert as_json.returncode == 1 and {"auth.inconsistent", "validation.none"} <= {f["check"] for f in json.loads(as_json.stdout)}
    bad = cli("--export", fix("not_an_export.json"))
    assert bad.returncode == 2 and "paths" in bad.stderr


def test_e2e_live_mode_against_moto(monkeypatch):
    """Builds a REST API in moto and runs the live CLI path (GetExport, GetStage, GetRestApi). moto's export is a
    bare Swagger 2 document without security schemes, so every method reads as open there; the stage and API
    checks run on moto's real response shapes."""
    pytest.importorskip("moto")
    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        apigw = boto3.client("apigateway", region_name="us-east-1")
        api_id = apigw.create_rest_api(name="example-api", endpointConfiguration={"types": ["REGIONAL"]})["id"]
        root = apigw.get_resources(restApiId=api_id)["items"][0]["id"]
        items = apigw.create_resource(restApiId=api_id, parentId=root, pathPart="items")["id"]
        apigw.put_method(restApiId=api_id, resourceId=items, httpMethod="GET", authorizationType="NONE")
        apigw.put_integration(restApiId=api_id, resourceId=items, httpMethod="GET", type="MOCK")
        apigw.create_deployment(restApiId=api_id, stageName="v1")
        session = boto3.Session(region_name="us-east-1")

        code, out, _ = run_cli(["--rest-api-id", api_id, "--stage-name", "v1", "--region", "us-east-1", "--json"],
                               session=session)
        found = {(f["check"], f["where"]) for f in json.loads(out)}
        assert code == 1
        assert {("stage.no_waf", "stage v1"), ("auth.none", "GET /items"), ("stage.no_access_logs", "stage v1"),
                ("execute_api.enabled", "api example-api")} <= found

        code, _, err = run_cli(["--rest-api-id", api_id, "--stage-name", "nope", "--region", "us-east-1"],
                               session=session)
        assert code == 2 and "error" in err                                  # a failed AWS call is never clean


def test_lambda_proxied_options_counts_as_open_for_shared_backend():
    doc = oas({"/items": {"options": {"x-amazon-apigateway-integration": integ("Admin")},
                          "get": {"security": [{"sigv4": []}], "x-amazon-apigateway-integration": integ("Admin")}}},
              SIGV4)
    assert ("WARN", "integration.shared_backend", "Admin") in checks(a.audit_integrations(a.load_methods(doc)))
    mock = oas({"/items": {"options": {"x-amazon-apigateway-integration": {"type": "mock"}},
                           "get": {"security": [{"sigv4": []}], "x-amazon-apigateway-integration": integ("Admin")}}},
               SIGV4)
    assert a.audit_integrations(a.load_methods(mock)) == []                # a mock preflight reaches no backend
