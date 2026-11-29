#!/usr/bin/env python3
"""Audit an API Gateway REST API for authorization gaps, WAF coverage and stage hardening.

Works from the read-only artefacts AWS already gives you, or fetches them live with boto3:

    aws apigateway get-export --rest-api-id ID --stage-name v1 --export-type oas30         --parameters extensions=apigateway oas.json
    aws apigateway get-stage    --rest-api-id ID --stage-name v1 > stage.json
    aws apigateway get-rest-api --rest-api-id ID > api.json
    aws wafv2 get-web-acl-for-resource         --resource-arn arn:aws:apigateway:REGION::/restapis/ID/stages/v1 > acl.json

    python apigw_rest_audit.py --export oas.json --stage stage.json --rest-api api.json --web-acl acl.json
    python apigw_rest_audit.py --export oas.json --allow-public 'GET /health' --fail-on WARN --json
    python apigw_rest_audit.py --rest-api-id ID --stage-name v1 --region us-east-1      # live, read-only

Checks:
- `audit_methods`: methods with no authorizer. HIGH when the method writes, or when a read in the same
  collection is protected (an open GET /items next to an IAM-protected GET /items/{id}). API-key-only methods
  (keys meter clients, they don't authenticate them). Body methods without a body validator or request model.
- `audit_integrations`: plain-HTTP backends; one Lambda serving both open and protected routes.
- `audit_tls`, `audit_rest_api`: TLS_1_0 minimum; the default execute-api endpoint still on.
- `audit_stage`: no WAF, no access logs, data tracing on, no stage throttle below the account default,
  unencrypted cache, no X-Ray.
- `audit_web_acl`: no rules, monitor-only (Count/Allow) rules, no blocking rate-based rule, no IP reputation
  or baseline managed groups. Custom rule groups aren't opened, so their findings drop to INFO.
- `audit(doc, stage, api, acl, allow_public)` runs them all; `fetch_live` reads the four inputs with boto3.
It reads OpenAPI 3 and Swagger 2 exports, `x-amazon-apigateway-any-method`, inherited `security`, `[]`
overrides and `{}` (anonymous) alternatives; the weakest alternative decides. `--allow-public '/path'` covers
GET and HEAD only; name the verb (`'POST /path'`) to allow-list a write.

Exit codes: 0 nothing at or above --fail-on (default HIGH); 1 findings at or above it; 2 bad arguments,
unreadable or wrong input files (UTF-16 PowerShell redirects are read), or a failed AWS call.
Python 3.10+, standard library; boto3 only in live mode. Test: python -m pytest -q test_apigw_rest_audit.py
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from dataclasses import asdict, dataclass

SEVERITIES = ("INFO", "WARN", "HIGH")
WRITE_VERBS = {"PUT", "POST", "PATCH", "DELETE", "ANY"}
BODY_VERBS = {"PUT", "POST", "PATCH", "ANY"}
SAFE_VERBS = {"GET", "HEAD"}
WAF_BLOCKING = {"Block", "Captcha", "Challenge"}
OPERATION_KEYS = {"get", "put", "post", "delete", "patch", "head", "options",
                  "x-amazon-apigateway-any-method"}
AUTH_RANK = {"none": 0, "api_key": 1, "unknown": 2, "iam": 3, "cognito": 3, "lambda": 3, "jwt": 3}
ACCOUNT_DEFAULT_RPS = 10000.0   # API Gateway per-Region account default; quota increases raise it
LAMBDA_IN_URI = re.compile(r":function:([^/:]+)")


@dataclass(frozen=True)
class Finding:
    severity: str
    check: str
    where: str
    message: str


@dataclass(frozen=True)
class Method:
    verb: str
    path: str
    auth: str        # none | api_key | iam | cognito | lambda | jwt | unknown
    op: dict

    @property
    def name(self) -> str:
        return f"{self.verb} {self.path}"


# ---------------------------------------------------------------- export parsing
def scheme_kind(scheme: dict) -> str:
    """Classify one OpenAPI/Swagger security scheme the way API Gateway exports it."""
    authtype = str(scheme.get("x-amazon-apigateway-authtype", "")).lower()
    authorizer = scheme.get("x-amazon-apigateway-authorizer") or {}
    az_type = str(authorizer.get("type", "")).lower()
    if authtype == "awssigv4":
        return "iam"
    if authtype == "cognito_user_pools" or az_type == "cognito_user_pools":
        return "cognito"
    if az_type == "jwt" or scheme.get("type") in ("oauth2", "openIdConnect"):
        return "jwt"
    if authtype == "custom" or az_type in ("token", "request"):
        return "lambda"
    if scheme.get("type") == "apiKey" and str(scheme.get("name", "")).lower() == "x-api-key":
        return "api_key"
    return "unknown"


def method_auth(op: dict, default_security, kinds: dict) -> str:
    """Effective auth of one operation: OpenAPI security entries are OR-ed, so the weakest decides."""
    security = op.get("security", default_security)
    if not security:                     # absent, null or []: anonymous
        return "none"
    if not isinstance(security, list):
        raise ValueError("'security' must be a list of requirement objects")
    weakest = None
    for alternative in security:
        if not alternative:              # {} = anonymous access is one of the options
            return "none"
        found = [kinds.get(name, "unknown") for name in alternative]
        strong = [k for k in found if AUTH_RANK[k] == 3]
        kind = strong[0] if strong else ("unknown" if "unknown" in found else "api_key")
        if weakest is None or AUTH_RANK[kind] < AUTH_RANK[weakest]:
            weakest = kind
    return weakest or "none"


def load_methods(doc: dict) -> list[Method]:
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        raise ValueError("export has no 'paths' object (expected an OpenAPI 3 or Swagger 2 export)")
    schemes = ((doc.get("components") or {}).get("securitySchemes")
               or doc.get("securityDefinitions") or {})
    kinds = {name: scheme_kind(s if isinstance(s, dict) else {}) for name, s in schemes.items()}
    methods = []
    for path, item in doc["paths"].items():
        if not isinstance(item, dict):
            raise ValueError(f"path {path!r} is not an object")
        for key, op in item.items():
            if key.lower() not in OPERATION_KEYS:
                continue
            if not isinstance(op, dict):
                raise ValueError(f"{key} {path} is not an object")
            verb = "ANY" if key.lower() == "x-amazon-apigateway-any-method" else key.upper()
            methods.append(Method(verb, path, method_auth(op, doc.get("security"), kinds), op))
    if not methods:
        raise ValueError("export contains no methods")
    return methods


def family(path: str) -> str:
    """'/items/{id}' -> '/items': the collection a route belongs to."""
    segments = [s for s in path.split("/") if s]
    while segments and segments[-1].startswith("{"):
        segments.pop()
    return "/" + "/".join(segments)


def related(a: str, b: str) -> bool:
    """Same collection ('/items' and '/items/{id}'). Index routes such as '/v1' are not related to '/v1/x';
    the root is only related to itself (an open GET / next to a protected /{proxy+} is a normal landing page)."""
    fa = family(a)
    return fa == family(b) and (fa != "/" or a == b)


# ---------------------------------------------------------------- checks
def _allow_listed(m: Method, patterns) -> bool:
    """'VERB /path' patterns match that verb; bare '/path' patterns only cover safe reads (GET/HEAD)."""
    for p in patterns:
        if fnmatch.fnmatchcase(m.name, p):
            return True
        if " " not in p and m.verb in SAFE_VERBS and fnmatch.fnmatchcase(m.path, p):
            return True
    return False


def _has_body_schema(op: dict) -> bool:
    def real(schema) -> bool:            # API Gateway's default 'Empty' model accepts anything
        return isinstance(schema, dict) and bool(schema) and not str(schema.get("$ref", "")).endswith("/Empty")
    content = (op.get("requestBody") or {}).get("content") or {}             # OpenAPI 3
    if any(isinstance(c, dict) and real(c.get("schema")) for c in content.values()):
        return True
    return any(isinstance(p, dict) and p.get("in") == "body" and real(p.get("schema"))   # Swagger 2
               for p in op.get("parameters") or [])


def _names(methods) -> str:
    return ", ".join(sorted(m.name for m in methods)[:4])


def audit_methods(methods: list[Method], doc: dict, allow_public=()) -> list[Finding]:
    out = []
    # Only protected READS make an open read inconsistent: public GET next to authenticated writes
    # (a catalog with admin updates) is a normal design.
    protected_reads = [m for m in methods if m.auth != "none" and m.verb in SAFE_VERBS]
    validators = doc.get("x-amazon-apigateway-request-validators") or {}
    if not isinstance(validators, dict):
        raise ValueError("x-amazon-apigateway-request-validators must be an object")
    for m in methods:
        if m.verb == "OPTIONS":
            if m.auth != "none":
                out.append(Finding("WARN", "auth.options_authorizer", m.name,
                                   "browsers send the CORS preflight without Authorization or x-api-key, so "
                                   "authorization on OPTIONS fails every preflight; leave OPTIONS open (mock)"))
        elif m.auth == "none":
            twins = [p for p in protected_reads if related(p.path, m.path)]
            if _allow_listed(m, allow_public):
                out.append(Finding("INFO", "auth.public_allowlisted", m.name, "unauthenticated by design (--allow-public)"))
            elif m.verb in WRITE_VERBS:
                out.append(Finding("HIGH", "auth.none_write", m.name,
                                   "write method has no authorization: any caller can change data"))
            elif twins:
                out.append(Finding("HIGH", "auth.inconsistent", m.name,
                                   f"no authorization, but reads in the same collection require it ({_names(twins)}); "
                                   "the open route can bypass that control"))
            else:
                out.append(Finding("WARN", "auth.none", m.name,
                                   "no authorization; add IAM, Cognito or a Lambda authorizer, "
                                   "or --allow-public it if it is meant to be public"))
        elif m.auth == "api_key":
            write = m.verb in WRITE_VERBS
            out.append(Finding("HIGH" if write else "WARN", "auth.api_key_only_write" if write else "auth.api_key_only",
                               m.name, "API keys identify and meter clients but do not authenticate them; "
                                       "add IAM, Cognito or a Lambda authorizer"))
        elif m.auth == "unknown":
            out.append(Finding("INFO", "auth.unknown_scheme", m.name, "security scheme not recognised; review by hand"))
        if m.verb in BODY_VERBS:
            name = m.op.get("x-amazon-apigateway-request-validator") or doc.get("x-amazon-apigateway-request-validator")
            v = validators.get(name) or {}
            if not v.get("validateRequestBody"):
                out.append(Finding("WARN", "validation.none", m.name,
                                   "no validator checks the request body: malformed or unexpected input reaches the backend"))
            elif not _has_body_schema(m.op):
                out.append(Finding("WARN", "validation.no_body_schema", m.name,
                                   "body validation is on but the method declares no request model, "
                                   "so there is nothing to validate the body against"))
    return out


def lambda_name(uri: str) -> str | None:
    match = LAMBDA_IN_URI.search(uri)
    return match.group(1) if match else None


def audit_integrations(methods: list[Method]) -> list[Finding]:
    wired = [m for m in methods if isinstance(m.op.get("x-amazon-apigateway-integration"), dict)]
    if not wired:
        return [Finding("INFO", "export.no_integrations", "export",
                        "no x-amazon-apigateway-integration blocks; re-export with "
                        "--parameters extensions=apigateway to audit backends")]
    out, by_function = [], {}
    for m in wired:
        integ = m.op["x-amazon-apigateway-integration"]
        uri = str(integ.get("uri", ""))
        if str(integ.get("type", "")).lower() in ("http", "http_proxy") and uri.lower().startswith("http://"):
            out.append(Finding("WARN", "integration.plain_http", m.name, f"backend is called over plain HTTP: {uri}"))
        fn = lambda_name(uri)
        if fn:
            by_function.setdefault(fn, []).append(m)
    for fn, ms in sorted(by_function.items()):
        # every method here reaches the function, so an open OPTIONS counts too (mocks have no function ARN)
        open_ = [m for m in ms if m.auth == "none"]
        gated = [m for m in ms if m.auth != "none"]
        if open_ and gated:
            out.append(Finding("WARN", "integration.shared_backend", fn,
                               f"one function serves open ({_names(open_)}) and protected ({_names(gated)}) "
                               "routes; it must check requestContext itself, not assume the caller was authorized"))
    return out


def audit_tls(policy) -> list[Finding]:
    if str(policy or "").upper() == "TLS_1_0":
        return [Finding("WARN", "tls.min_version", "api",
                        "minimum TLS 1.0 (security policy TLS_1_0), which can't be updated to TLS_1_2: move to an "
                        "enhanced SecurityPolicy_* policy with endpointAccessMode BASIC, then STRICT once access logs "
                        "($context.tlsVersion) show no old clients")]
    return []


def audit_rest_api(api: dict) -> list[Finding]:
    if api.get("disableExecuteApiEndpoint"):
        return []
    return [Finding("INFO", "execute_api.enabled", f"api {api.get('name') or api.get('id', '?')}",
                    "default execute-api endpoint is reachable; if clients use a custom domain "
                    "(mTLS, custom TLS policy), disable it so those controls cannot be bypassed")]


def audit_stage(stage: dict, endpoint_types=()) -> list[Finding]:
    where = f"stage {stage.get('stageName', '?')}"
    out = []
    if not stage.get("webAclArn"):
        private = "PRIVATE" in endpoint_types
        out.append(Finding("INFO" if private else "HIGH", "stage.no_waf", where,
                           "no AWS WAF web ACL: SQL injection, bad-reputation IPs and floods reach the backend"))
    if not (stage.get("accessLogSettings") or {}).get("destinationArn"):
        out.append(Finding("WARN", "stage.no_access_logs", where,
                           "access logging off: no per-request audit trail (caller, IP, route, status)"))
    settings = stage.get("methodSettings") or {}
    if not isinstance(settings, dict):
        raise ValueError("stage methodSettings must be an object")
    for key, s in sorted(settings.items()):
        if not isinstance(s, dict):
            raise ValueError(f"methodSettings[{key!r}] must be an object")
        if s.get("dataTraceEnabled"):
            out.append(Finding("HIGH", "stage.data_trace", f"{where} {key}",
                               "data tracing writes full request/response bodies (account data, PII) to CloudWatch Logs"))
        if s.get("cachingEnabled") and not s.get("cacheDataEncrypted"):
            out.append(Finding("WARN", "stage.cache_unencrypted", f"{where} {key}", "response cache is not encrypted"))
    if not _throttled(settings.get("*/*") or {}):          # '*/*' is the stage-wide default for every method
        per_method = sorted(k for k, s in settings.items() if k != "*/*" and _throttled(s))
        if per_method:
            out.append(Finding("INFO", "stage.partial_throttle", where,
                               f"only {', '.join(per_method[:4])} throttled; every other method falls back to the "
                               f"account default ({ACCOUNT_DEFAULT_RPS:,.0f} rps)"))
        else:
            out.append(Finding("WARN", "stage.no_throttle", where,
                               f"no stage throttle below the account default ({ACCOUNT_DEFAULT_RPS:,.0f} rps, "
                               "shared by every API in the Region); usage plans are not checked"))
    if not stage.get("tracingEnabled"):
        out.append(Finding("INFO", "stage.no_tracing", where, "X-Ray tracing off"))
    return out


def _throttled(s: dict) -> bool:
    rate = s.get("throttlingRateLimit")
    return isinstance(rate, (int, float)) and not isinstance(rate, bool) and 0 <= rate < ACCOUNT_DEFAULT_RPS


def _can_block(rule: dict) -> bool:
    """Own rules: Block/Captcha/Challenge. Rule groups: unless overridden to Count (inner overrides not resolved)."""
    if "Action" in rule:
        return bool(set(rule.get("Action") or {}) & WAF_BLOCKING)
    return "Count" not in (rule.get("OverrideAction") or {})


def audit_web_acl(acl: dict) -> list[Finding]:
    """Accepts get-web-acl / get-web-acl-for-resource output or a bare WebACL object."""
    if "WebACL" in acl:
        web = acl["WebACL"]
    elif "Rules" in acl or "DefaultAction" in acl:
        web = acl
    elif not acl:
        web = None
    else:
        raise ValueError("web-acl JSON has no WebACL, Rules or DefaultAction")
    if not web:                          # get-web-acl-for-resource with nothing attached
        return []
    where = f"web-acl {web.get('Name', '?')}"
    rules = web.get("Rules") or []
    default_block = "Block" in (web.get("DefaultAction") or {})
    if not rules:
        return [Finding("INFO" if default_block else "HIGH", "waf.no_rules", where,
                        "web ACL has no rules" + ("" if default_block else " and allows everything by default"))]
    out, managed, custom_group, any_block, rate_ok = [], set(), False, False, False
    for r in rules:
        statement = r.get("Statement") or {}
        group = statement.get("ManagedRuleGroupStatement") or statement.get("RuleGroupReferenceStatement")
        if statement.get("ManagedRuleGroupStatement"):
            managed.add(group.get("Name"))
        elif group:
            custom_group = True
        if group:
            counted = sorted(o.get("Name", "?") for o in group.get("RuleActionOverrides") or []
                             if "Count" in (o.get("ActionToUse") or {}))
            if counted:
                out.append(Finding("INFO", "waf.rule_overrides", f"{where} {r.get('Name')}",
                                   f"{len(counted)} rule(s) overridden to Count: {', '.join(counted[:5])}; "
                                   "check the group still blocks something"))
        blocks = _can_block(r)
        any_block |= blocks
        if "Allow" in (r.get("Action") or {}):
            out.append(Finding("WARN", "waf.allow_rule", f"{where} {r.get('Name')}",
                               "Allow ends evaluation: matching requests skip every later rule; check its scope"))
        elif not blocks:
            out.append(Finding("WARN", "waf.count_mode", f"{where} {r.get('Name')}",
                               "rule is in Count mode: it records matches but blocks nothing"))
        if "RateBasedStatement" in statement and blocks:
            rate_ok = True
    if not default_block and not any_block:
        out.append(Finding("HIGH", "waf.monitor_only", where,
                           "no rule can block (Count/Allow only) and the default action allows: nothing is stopped"))
    note = " (a custom rule group was not inspected)" if custom_group else ""
    if not rate_ok and "AWSManagedRulesAntiDDoSRuleSet" not in managed:
        out.append(Finding("INFO" if custom_group else "WARN", "waf.no_rate_limit", where,
                           "no blocking rate-based rule: one client can drive traffic up to the stage throttle" + note))
    if "AWSManagedRulesAmazonIpReputationList" not in managed:
        out.append(Finding("INFO", "waf.no_ip_reputation", where, "Amazon IP reputation list not used" + note))
    if not managed & {"AWSManagedRulesCommonRuleSet", "AWSManagedRulesKnownBadInputsRuleSet"}:
        out.append(Finding("INFO", "waf.no_baseline", where,
                           "no Core rule set / Known bad inputs managed group (OWASP-style baseline)" + note))
    return out


def _obj(value, label: str, keys=()) -> dict | None:
    """Reject a wrong file early: a misplaced input would otherwise produce a misleading audit."""
    if value is None:
        return None
    if not isinstance(value, dict) or (keys and not any(k in value for k in keys)):
        raise ValueError(f"{label} JSON does not look like {label} output (expected one of {', '.join(keys)})")
    return value


def audit(doc: dict, stage=None, api=None, acl=None, allow_public=()) -> list[Finding]:
    stage = _obj(stage, "get-stage", ("stageName", "deploymentId"))
    api = _obj(api, "get-rest-api", ("id", "rootResourceId"))
    acl = _obj(acl, "web-acl")
    methods = load_methods(doc)
    out = audit_methods(methods, doc, allow_public) + audit_integrations(methods)
    out += audit_tls((api or {}).get("securityPolicy") or doc.get("x-amazon-apigateway-security-policy"))
    types = ((api or {}).get("endpointConfiguration") or {}).get("types") or []
    if api is not None:
        out += audit_rest_api(api)
    if stage is not None:
        out += audit_stage(stage, types)
    else:
        out.append(Finding("INFO", "stage.not_checked", "stage",
                           "no stage supplied: WAF association, logging and throttling not checked"))
    if acl is not None:
        out += audit_web_acl(acl)
    inspected = bool(acl and (acl.get("WebACL") or "Rules" in acl or "DefaultAction" in acl))
    if not inspected and stage and stage.get("webAclArn"):
        out.append(Finding("INFO", "waf.not_checked", "web-acl", "web ACL attached but not supplied (--web-acl)"))
    return sorted(out, key=lambda f: (-SEVERITIES.index(f.severity), f.check, f.where))


# ---------------------------------------------------------------- I/O
def load_json(path: str):
    with open(path, "rb") as fh:
        raw = fh.read()
    # Windows PowerShell 5.1 `>` writes UTF-16 with a BOM
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    return json.loads(text)


def _strip(resp: dict) -> dict:
    return {k: v for k, v in resp.items() if k != "ResponseMetadata"}


def fetch_live(rest_api_id: str, stage_name: str, region: str | None, session=None):
    """Read-only: apigateway GetExport/GetStage/GetRestApi and wafv2 GetWebACLForResource."""
    if session is None:
        import boto3                     # only needed in live mode
        session = boto3.Session(region_name=region)
    region = region or session.region_name
    if not region:
        raise ValueError("--region is required for live mode (no default region configured)")
    apigw = session.client("apigateway", region_name=region)
    body = apigw.get_export(restApiId=rest_api_id, stageName=stage_name, exportType="oas30",
                            parameters={"extensions": "apigateway"}, accepts="application/json")["body"].read()
    stage = _strip(apigw.get_stage(restApiId=rest_api_id, stageName=stage_name))
    api = _strip(apigw.get_rest_api(restApiId=rest_api_id))
    acl = None
    if stage.get("webAclArn"):
        arn = f"arn:aws:apigateway:{region}::/restapis/{rest_api_id}/stages/{stage_name}"
        acl = _strip(session.client("wafv2", region_name=region).get_web_acl_for_resource(ResourceArn=arn))
    return json.loads(body), stage, api, acl


def main(argv=None, session=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--export", help="OpenAPI/Swagger export (get-export, ideally with extensions=apigateway)")
    ap.add_argument("--stage", help="get-stage JSON")
    ap.add_argument("--rest-api", help="get-rest-api JSON")
    ap.add_argument("--web-acl", help="get-web-acl or get-web-acl-for-resource JSON")
    ap.add_argument("--rest-api-id", help="live mode: fetch everything read-only with boto3")
    ap.add_argument("--stage-name", help="live mode stage")
    ap.add_argument("--region")
    ap.add_argument("--allow-public", action="append", default=[], metavar="PATTERN",
                    help="intentionally public route, e.g. 'GET /health' or '/public/*' (repeatable)")
    ap.add_argument("--fail-on", choices=SEVERITIES, default="HIGH")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):           # never crash (exit 1 = "findings") on an unencodable path
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    try:
        if args.rest_api_id and (args.export or args.stage or args.rest_api or args.web_acl):
            raise ValueError("use either --rest-api-id (live) or file inputs, not both")
        if args.rest_api_id:
            if not args.stage_name:
                raise ValueError("--stage-name is required with --rest-api-id")
            doc, stage, api, acl = fetch_live(args.rest_api_id, args.stage_name, args.region, session)
        elif args.export:
            doc = load_json(args.export)
            stage = load_json(args.stage) if args.stage else None
            api = load_json(args.rest_api) if args.rest_api else None
            acl = load_json(args.web_acl) if args.web_acl else None
        else:
            raise ValueError("give --export FILE or --rest-api-id ID --stage-name NAME")
        findings = audit(doc, stage, api, acl, args.allow_public)
    except Exception as exc:              # unreadable input or AWS error: never a silent "clean"
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.severity:<5} {f.check:<26} {f.where}: {f.message}")
        counts = {s: sum(f.severity == s for f in findings) for s in reversed(SEVERITIES)}
        print("summary: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
    threshold = SEVERITIES.index(args.fail_on)
    return 1 if any(SEVERITIES.index(f.severity) >= threshold for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
