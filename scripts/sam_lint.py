#!/usr/bin/env python3
"""Static lint for AWS SAM serverless stacks: API Gateway, SQS, SNS, Lambda code and Step Functions.

Reads a SAM or CloudFormation template, the state machine definitions it references (Definition,
DefinitionString or a local DefinitionUri) and the Python handler of every function with a local CodeUri.
Nothing is deployed or executed. Each check is a defect that passed `sam deploy` and still broke the stack:

  HIGH    api.no_auth                  non-OPTIONS method (OpenAPI body, Api/HttpApi event, ApiGateway::Method)
                                       with no authorizer: a sign-in page in front is not an API control
  HIGH    api.sqs_body_not_urlencoded  SQS service integration whose `MessageBody=` isn't $util.urlEncode'd:
                                       '&', '+' and '%' in the body corrupt the message
  MEDIUM  api.errors_masked            AWS integration that maps every backend response to one 2xx
  MEDIUM  sqs.no_dlq                   queue (not itself a DLQ) with no RedrivePolicy
  MEDIUM  sns.no_subscription          topic with no subscription in the template: publishes reach no one
  HIGH    lambda.sqs_first_record_only SQS-triggered handler reads Records[0] while BatchSize > 1 (default 10)
  HIGH    python.undefined_name        a name read but never bound or imported (NameError on that path)
  HIGH    lambda.env_missing           os.environ['X'] read, X not configured and not a Lambda runtime variable
  MEDIUM  lambda.env_mismatch          `caller_id = os.environ.get('OTHER')` while CALLER_ID is set and unread
  LOW     lambda.env_unused            function-level variable never read (skipped when keys are dynamic)
  HIGH    threshold.drift              one gate with different numbers in a Lambda and in an ASL Choice of a
                                       state machine that invokes it (MEDIUM when the link can't be traced)
  INFO    threshold.duplicated         the same gate in code and ASL: keep one source of truth
  MEDIUM  asl.no_catch                 Task state with no Catch: a failure ends the run and nobody is told
  LOW     *.not_parsed / asl.jsonata   inputs it couldn't read (reported, never silently skipped)

- `lint(template_path)`: (findings, state machine definitions).
- `simulate(machines, data)`: which way each Choice state goes for given variable values (numeric, boolean
  and presence tests; And/Or/Not); "undetermined" when a variable isn't supplied.
- CLI:
    python sam_lint.py backend/template.yaml                      # table; exit 1 if any HIGH
    python sam_lint.py backend/template.yaml --json
    python sam_lint.py backend/template.yaml --simulate neutral_score=0.77 --simulate approved=false
Limits: code-to-machine links come from Ref, GetAtt and ${X} (hard-coded ARNs give MEDIUM "link unknown");
external OpenAPI files and JSONata Choice conditions are reported LOW, not analysed; Python handlers only.

Exit codes: 0 no HIGH findings, 1 at least one HIGH, 2 bad arguments, an unreadable template or PyYAML missing.
Python 3.10+; needs PyYAML (CloudFormation short tags such as !Ref, !Sub and !If are handled).
Test: python -m pytest -q test_sam_lint.py
"""
from __future__ import annotations

import argparse
import ast
import builtins
import json
import math
import re
import sys
import warnings
from pathlib import Path

from apigw_rest_audit import method_auth, scheme_kind  # same OpenAPI security semantics in both tools

try:
    import yaml
except ImportError:  # the CLI reports it with exit 2; importing the module still works
    yaml = None

SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}
NUMERIC_OPS = {
    "NumericLessThan": "<", "NumericLessThanEquals": "<=", "NumericGreaterThan": ">",
    "NumericGreaterThanEquals": ">=", "NumericEquals": "==",
}
PY_OPS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "=="}
FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "=="}
COMPARE = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
           ">=": lambda a, b: a >= b, "==": lambda a, b: a == b}
LAMBDA_RUNTIME_ENV = {
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_LAMBDA_FUNCTION_NAME", "AWS_EXECUTION_ENV", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "AWS_LAMBDA_FUNCTION_VERSION",
    "AWS_LAMBDA_INITIALIZATION_TYPE", "AWS_LAMBDA_LOG_GROUP_NAME", "AWS_LAMBDA_LOG_STREAM_NAME",
    "AWS_LAMBDA_RUNTIME_API", "AWS_XRAY_CONTEXT_MISSING", "AWS_XRAY_DAEMON_ADDRESS", "_X_AMZN_TRACE_ID",
    "LAMBDA_TASK_ROOT", "LAMBDA_RUNTIME_DIR", "_HANDLER", "TZ", "LANG", "PATH", "LD_LIBRARY_PATH", "PYTHONPATH",
    "AWS_ACCESS_KEY", "AWS_LAMBDA_MAX_CONCURRENCY", "AWS_LAMBDA_METADATA_API", "AWS_LAMBDA_METADATA_TOKEN",
    "NODE_PATH", "NODE_OPTIONS", "GEM_PATH", "AWS_LAMBDA_DOTNET_PREJIT",
}  # reserved and other defined variables from the Lambda developer guide (configuration-envvars)
MODULE_DUNDERS = {"__file__", "__name__", "__doc__", "__builtins__", "__spec__", "__package__", "__loader__",
                  "__path__", "__annotations__", "__class__", "__debug__", "__dict__", "__module__", "__qualname__"}


# ---------- loading ----------

def _cfn_tag(loader, suffix: str, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    else:  # pragma: no cover
        raise yaml.constructor.ConstructorError(None, None, f"unsupported node for !{suffix}", node.start_mark)
    if suffix == "Ref":
        return {"Ref": value}
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {f"Fn::{suffix}": value}


_LOADER = None


def _cfn_loader():
    """A SafeLoader subclass that turns !Ref x into {'Ref': x} and !Sub/!GetAtt/!If ... into {'Fn::Sub': ...}."""
    global _LOADER
    if yaml is None:
        raise RuntimeError("PyYAML is required: pip install pyyaml")
    if _LOADER is None:
        _LOADER = type("CfnLoader", (yaml.SafeLoader,), {})
        _LOADER.add_multi_constructor("!", _cfn_tag)
    return _LOADER


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: not UTF-8 ({exc.reason})") from exc


def load_template(path: Path) -> dict:
    data = yaml.load(_read(path), Loader=_cfn_loader())
    if not isinstance(data, dict) or not isinstance(data.get("Resources"), dict):
        raise ValueError(f"{path}: not a CloudFormation/SAM template (no Resources map)")
    return data


def _finding(sev: str, check: str, where: str, msg: str) -> dict:
    return {"severity": sev, "check": check, "where": where, "message": msg}


def _d(value) -> dict:
    """value if it is a plain mapping, else {} (Properties: null, intrinsic functions, strings...)."""
    return value if isinstance(value, dict) and not _is_intrinsic(value) else {}


def _is_intrinsic(value) -> bool:
    return isinstance(value, dict) and len(value) == 1 and next(iter(value)) in ("Ref", "Condition") or (
        isinstance(value, dict) and any(str(k).startswith("Fn::") for k in value))


def _resources(tpl: dict, *types: str):
    for name, res in tpl["Resources"].items():
        if isinstance(res, dict) and res.get("Type") in types:
            yield name, _d(res.get("Properties"))


def _events(props: dict):
    events = props.get("Events")
    items = events.values() if isinstance(events, dict) else events if isinstance(events, list) else []
    for ev in items:
        if isinstance(ev, dict):
            yield ev.get("Type"), _d(ev.get("Properties"))


def _refs(obj) -> set[str]:
    """Logical IDs referenced via Ref / GetAtt / ${X} anywhere inside obj."""
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "Ref" and isinstance(v, str):
                out.add(v)
            elif k == "Fn::GetAtt":
                if isinstance(v, list) and v:
                    out.add(str(v[0]))
                elif isinstance(v, str):
                    out.add(v.split(".", 1)[0])
            out |= _refs(v)
    elif isinstance(obj, list):
        for v in obj:
            out |= _refs(v)
    elif isinstance(obj, str):
        out |= set(re.findall(r"\$\{([A-Za-z0-9]+)(?:\.[A-Za-z]+)?\}", obj))
    return out


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------- API Gateway ----------

def _authorizer_set(auth) -> bool:
    auth = _d(auth)
    return bool(auth.get("DefaultAuthorizer")) and auth.get("DefaultAuthorizer") != "NONE"


def _body(props: dict) -> dict | None:
    """The inline OpenAPI body, or None (external file, or an intrinsic such as Fn::Transform AWS::Include)."""
    body = props.get("DefinitionBody") or props.get("Body")
    return body if isinstance(body, dict) and not _is_intrinsic(body) else None


AUTHORIZED = {"iam", "cognito", "lambda", "jwt", "unknown"}  # unknown: a SAM or other authorizer not in the body


def _integration_findings(where: str, integ: dict) -> list[dict]:
    out = []
    uri = json.dumps(integ.get("uri") or integ.get("Uri") or "")
    templates = " ".join(str(v) for v in _d(integ.get("requestTemplates") or integ.get("RequestTemplates")).values())
    raw_body = re.search(r"MessageBody=\$input\.", templates) or (
        "MessageBody=" in templates and "urlEncode" not in templates)  # #set($b=$util.urlEncode(...)) is fine
    if ":sqs:" in uri and raw_body:
        out.append(_finding("HIGH", "api.sqs_body_not_urlencoded", where,
                            "use MessageBody=$util.urlEncode($input.body); raw '&', '+', '%' corrupt the message"))
    if str(integ.get("type") or integ.get("Type") or "").lower() == "aws":  # aws_proxy passes status through
        responses = integ.get("responses")
        if isinstance(responses, dict):
            pairs = [(k, _d(v)) for k, v in responses.items()]
        else:  # ApiGateway::Method IntegrationResponses list
            pairs = [(_d(r).get("SelectionPattern") or "default", _d(r))
                     for r in (integ.get("IntegrationResponses") or []) if isinstance(r, dict)]
        status = lambda r: str(r.get("statusCode") or r.get("StatusCode") or "")  # noqa: E731
        if pairs and all(k == "default" and status(r).startswith("2") for k, r in pairs):
            out.append(_finding("MEDIUM", "api.errors_masked", where,
                                "only a default 2xx integration response: backend errors are reported as success"))
    return out


def check_api(tpl: dict) -> list[dict]:
    out = []
    glob = _d(tpl.get("Globals"))
    apis: dict[str, tuple[bool, set]] = {}  # logical id -> (default authorizer, {(METHOD, path)} defined in body)
    for name, props in _resources(tpl, "AWS::Serverless::Api", "AWS::Serverless::HttpApi", "AWS::ApiGateway::RestApi"):
        glob_key = {"AWS::Serverless::Api": "Api", "AWS::Serverless::HttpApi": "HttpApi"}.get(
            tpl["Resources"][name].get("Type"))
        default_auth = _authorizer_set(props.get("Auth")) or (
            bool(glob_key) and _authorizer_set(_d(glob.get(glob_key)).get("Auth")))
        body = _body(props)
        ops: set = set()
        if body is None:
            if props.get("DefinitionUri") or props.get("BodyS3Location") or props.get("DefinitionBody")                     or props.get("Body"):
                out.append(_finding("LOW", "api.not_parsed", name,
                                    "OpenAPI definition is in an external file or an intrinsic (AWS::Include): "
                                    "auth/integration checks skipped"))
            apis[name] = (default_auth, ops)
            continue
        root_security = body.get("security")
        schemes = _d(body.get("components")).get("securitySchemes") or body.get("securityDefinitions") or {}
        kinds = {n: scheme_kind(sc if isinstance(sc, dict) else {}) for n, sc in _d(schemes).items()}
        for path, methods in _d(body.get("paths")).items():
            for method, op in _d(methods).items():
                if method.lower() == "x-amazon-apigateway-any-method":
                    method = "ANY"
                if not isinstance(op, dict) or method.startswith("x-") or method == "parameters":
                    continue
                ops.add((method.upper(), path))
                where = f"{name} {method.upper()} {path}"
                if "security" in op or root_security is not None:
                    kind = method_auth(op, root_security, kinds)  # weakest alternative decides; {} is anonymous
                    authed = kind in AUTHORIZED
                else:
                    kind, authed = "none", default_auth
                if method.lower() != "options" and not authed:
                    out.append(_finding("HIGH", "api.no_auth", where,
                                        "API key only: keys meter clients, they don't authenticate them"
                                        if kind == "api_key" else
                                        "no authorizer: anyone with the URL can post (front-end sign-in is not a control)"))
                out += _integration_findings(where, _d(op.get("x-amazon-apigateway-integration")))
        apis[name] = (default_auth, ops)
    for fname, props in _resources(tpl, "AWS::Serverless::Function"):
        for etype, ev in _events(props):
            if etype not in ("Api", "HttpApi"):
                continue
            method, path = str(ev.get("Method", "ANY")).upper(), str(ev.get("Path", "/"))
            api_ids = _refs(ev.get("RestApiId") or ev.get("ApiId"))
            api_id = next(iter(api_ids), None)
            if api_id in apis and (method, path) in apis[api_id][1]:
                continue  # already judged through the OpenAPI body
            event_auth = _d(ev.get("Auth")).get("Authorizer")
            if event_auth:
                authed = event_auth != "NONE"
            elif api_id in apis:
                authed = apis[api_id][0]
            else:
                authed = _authorizer_set(_d(glob.get("Api" if etype == "Api" else "HttpApi")).get("Auth"))
            if method != "OPTIONS" and not authed:
                out.append(_finding("HIGH", "api.no_auth", f"{fname} event {etype} {method} {path}",
                                    "function API event without an authorizer"))
    for name, props in _resources(tpl, "AWS::ApiGateway::Method"):
        method = str(props.get("HttpMethod", "")).upper()
        if method != "OPTIONS" and str(props.get("AuthorizationType", "NONE")).upper() == "NONE":
            out.append(_finding("HIGH", "api.no_auth", name, "AuthorizationType NONE"))
        out += _integration_findings(name, _d(props.get("Integration")))
    return out


# ---------- SQS / SNS ----------

def check_messaging(tpl: dict) -> list[dict]:
    out = []
    queues = dict(_resources(tpl, "AWS::SQS::Queue"))
    dlqs = set()
    for props in queues.values():
        dlqs |= _refs(props.get("RedrivePolicy"))
    for name, props in queues.items():
        if not props.get("RedrivePolicy") and name not in dlqs and not props.get("RedriveAllowPolicy"):
            out.append(_finding("MEDIUM", "sqs.no_dlq", name, "no RedrivePolicy: poison messages retry until retention"))
    subscribed = set()
    for _, props in _resources(tpl, "AWS::SNS::Subscription"):
        subscribed |= _refs(props.get("TopicArn"))
    for _, props in _resources(tpl, "AWS::Serverless::Function"):
        for etype, ev in _events(props):
            if etype == "SNS":
                subscribed |= _refs(ev.get("Topic"))
    for name, props in _resources(tpl, "AWS::SNS::Topic"):
        if not props.get("Subscription") and name not in subscribed:
            out.append(_finding("MEDIUM", "sns.no_subscription", name,
                                "no subscription in the template: publishes reach no one unless subscribed elsewhere"))
    return out


# ---------- Lambda code ----------

def _env_names(environment) -> set[str] | None:
    """Configured variable names, or None when they are not knowable statically (Fn::If, Ref...)."""
    if environment is None:
        return set()
    if not isinstance(environment, dict) or _is_intrinsic(environment):
        return None
    variables = environment.get("Variables")
    if variables is None:
        return set()
    if not isinstance(variables, dict) or _is_intrinsic(variables):
        return None
    return {str(k) for k in variables}


def _functions(tpl: dict, base: Path):
    """dicts: id, file, env (None = unknown), own_env, batches."""
    glob = _d(_d(tpl.get("Globals")).get("Function"))
    glob_env = _env_names(glob.get("Environment"))
    esm_batches: dict[str, list[int]] = {}
    queue_ids = {n for n, _ in _resources(tpl, "AWS::SQS::Queue")}
    for _, props in _resources(tpl, "AWS::Lambda::EventSourceMapping"):
        if _refs(props.get("EventSourceArn")) & queue_ids or ":sqs:" in json.dumps(props.get("EventSourceArn", "")):
            for fn in _refs(props.get("FunctionName")):
                esm_batches.setdefault(fn, []).append(_int(props.get("BatchSize"), 10))
    for name, props in _resources(tpl, "AWS::Serverless::Function"):
        code_uri = props.get("CodeUri")
        handler = props.get("Handler") or glob.get("Handler") or ""
        if not isinstance(code_uri, str) or not isinstance(handler, str) or "." not in handler:
            yield {"id": name, "file": None, "why": "CodeUri/Handler not a local path"}
            continue
        module = handler.rsplit(".", 1)[0].replace(".", "/")
        own_env = _env_names(props.get("Environment"))
        env = None if own_env is None or glob_env is None else own_env | glob_env
        batches = [_int(ev.get("BatchSize"), 10) for etype, ev in _events(props) if etype == "SQS"]
        yield {"id": name, "file": base / code_uri / f"{module}.py", "env": env, "own_env": own_env,
               "batches": batches + esm_batches.get(name, [])}


def defined_names(tree: ast.AST) -> set[str]:
    """Every name bound anywhere in the module (scope-insensitive on purpose: low false positives)."""
    names: set[str] = set()
    type_params = tuple(getattr(ast, n) for n in ("TypeVar", "ParamSpec", "TypeVarTuple") if hasattr(ast, n))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif type_params and isinstance(node, type_params) and getattr(node, "name", None):
            names.add(str(getattr(node, "name")))
    return names


def undefined_names(tree: ast.AST) -> dict[str, int]:
    """name -> first line where it is read but never bound (star imports disable the check)."""
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(tree)):
        return {}
    known = defined_names(tree) | set(dir(builtins)) | MODULE_DUNDERS
    out: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in known:
            out.setdefault(node.id, node.lineno)
    return out


def _is_environ(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ")


def env_access(node: ast.AST) -> tuple[str, str | None] | None:
    """('read'|'subscript', key or None if dynamic) for os.environ.get / os.getenv / getenv / os.environ[...] reads."""
    if isinstance(node, ast.Call) and node.args:
        f = node.func
        is_get = isinstance(f, ast.Attribute) and f.attr == "get" and _is_environ(f.value)
        is_getenv = (isinstance(f, ast.Attribute) and f.attr == "getenv") or (
            isinstance(f, ast.Name) and f.id == "getenv")
        if is_get or is_getenv:
            arg = node.args[0]
            return "read", (str(arg.value) if isinstance(arg, ast.Constant) else None)
    if isinstance(node, ast.Subscript) and _is_environ(node.value) and isinstance(node.ctx, ast.Load):
        key = node.slice
        return "subscript", (str(key.value) if isinstance(key, ast.Constant) else None)
    return None


def _records_first_index(tree: ast.AST) -> int | None:
    """Line of `...['Records'][0]` / `.get('Records')[0]` (directly or via a variable bound to it)."""
    def is_records(node: ast.AST) -> bool:
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            return node.slice.value == "Records"
        return bool(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                    and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "Records")
    aliases = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) and is_records(n.value)
               for t in n.targets if isinstance(t, ast.Name)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 0
                and (is_records(node.value) or (isinstance(node.value, ast.Name) and node.value.id in aliases))):
            return node.lineno
    return None


def _gate_var(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return node.slice.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
        return node.args[0].value
    return None


def _number(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    return None


def python_gates(tree: ast.AST) -> list[tuple[str, str, float, int]]:
    """(variable, op, number, line) for `x < 0.5`, `0.5 > x`, `s['x'] >= 0.9`, `s.get('x') < 1`, `o.x == 2`."""
    out = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in PY_OPS):
            continue
        op = PY_OPS[type(node.ops[0])]
        left, right = node.left, node.comparators[0]
        if _number(right) is not None and _gate_var(left):
            out.append((_gate_var(left), op, _number(right), node.lineno))
        elif _number(left) is not None and _gate_var(right):
            out.append((_gate_var(right), FLIP[op], _number(left), node.lineno))
    return out


def check_lambdas(tpl: dict, base: Path) -> tuple[list[dict], list[tuple]]:
    out: list[dict] = []
    gates: list[tuple] = []  # (var, op, num, where, function id)
    for fn in _functions(tpl, base):
        name, file = fn["id"], fn["file"]
        if file is None or not file.is_file():
            out.append(_finding("LOW", "lambda.not_parsed", name,
                                f"{fn.get('why') or str(file) + ' not found'}: code checks skipped"))
            continue
        text = _read(file)
        try:
            with warnings.catch_warnings():  # e.g. invalid '\E' escapes in prints; not our concern
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(text, filename=str(file))
        except SyntaxError as exc:
            out.append(_finding("HIGH", "python.syntax_error", f"{name} ({file.as_posix()}):{exc.lineno}", str(exc.msg)))
            continue
        where = f"{name} ({file.as_posix()})"
        for var, line in sorted(undefined_names(tree).items(), key=lambda kv: kv[1]):
            out.append(_finding("HIGH", "python.undefined_name", f"{where}:{line}",
                                f"'{var}' is never defined: NameError when this line runs"))
        line = _records_first_index(tree)
        if line and any(b > 1 for b in fn["batches"]):
            out.append(_finding("HIGH", "lambda.sqs_first_record_only", f"{where}:{line}",
                                f"reads Records[0] but BatchSize={max(fn['batches'])}: other messages in a batch are "
                                "deleted unprocessed; loop over Records (and report batchItemFailures)"))
        env = fn["env"]
        read_keys, dynamic = set(), False
        for node in ast.walk(tree):
            acc = env_access(node)
            if acc:
                kind, key = acc
                dynamic |= key is None
                if key:
                    read_keys.add(key)
                if env is not None and kind == "subscript" and key and key not in env and key not in LAMBDA_RUNTIME_ENV:
                    out.append(_finding("HIGH", "lambda.env_missing", f"{where}:{getattr(node, 'lineno', '?')}",
                                        f"os.environ['{key}'] but {key} is not configured: KeyError at cold start"))
            if env is not None and isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                acc = env_access(node.value)
                var = node.targets[0].id.upper()
                if acc and acc[1] and var in env and acc[1] != var and not re.search(
                        rf"['\"]{re.escape(var)}['\"]", text):
                    out.append(_finding("MEDIUM", "lambda.env_mismatch", f"{where}:{node.lineno}",
                                        f"{node.targets[0].id} reads {acc[1]} although {var} is configured and "
                                        "never read"))
        if fn["own_env"] and not dynamic:
            for unused in sorted(fn["own_env"] - read_keys - LAMBDA_RUNTIME_ENV):
                if not re.search(rf"\b{re.escape(unused)}\b", text):
                    out.append(_finding("LOW", "lambda.env_unused", where, f"{unused} is configured but never read"))
        for var, op, num, gline in python_gates(tree):
            gates.append((var, op, num, f"{where}:{gline}", name))
    return out, gates


# ---------- Step Functions ----------

def _load_definition(text: str, suffix: str):
    loader = (lambda t: yaml.load(t, Loader=_cfn_loader())) if suffix in (".yaml", ".yml") else json.loads
    try:
        return loader(text)
    except (json.JSONDecodeError, yaml.YAMLError):
        # DefinitionSubstitutions placeholders like ${Threshold} make the file invalid JSON until deployed;
        # quote them (never invent a number: a fake 0 would create false threshold drift / wrong simulation)
        return loader(re.sub(r'(?<!")\$\{(\w+)\}(?!")', r'"${\1}"', text))


def _state_machines(tpl: dict, base: Path):
    function_ids = {n for n, _ in _resources(tpl, "AWS::Serverless::Function", "AWS::Lambda::Function")}
    for name, props in _resources(tpl, "AWS::Serverless::StateMachine", "AWS::StepFunctions::StateMachine"):
        definition = props.get("Definition")
        if definition is None and isinstance(props.get("DefinitionString"), str):
            try:
                definition = json.loads(props["DefinitionString"])
            except json.JSONDecodeError:
                definition = None
        uri = props.get("DefinitionUri")
        if definition is None and isinstance(uri, str) and (base / uri).is_file():
            try:
                definition = _load_definition(_read(base / uri), (base / uri).suffix)
            except (json.JSONDecodeError, yaml.YAMLError):
                definition = None
        linked = (_refs(props) & function_ids) or None  # None = cannot tell which functions it invokes
        yield name, (definition if isinstance(definition, dict) else None), linked


def walk_states(states, prefix: str = ""):
    for sname, st in (states.items() if isinstance(states, dict) else []):
        if not isinstance(st, dict):
            continue
        yield f"{prefix}{sname}", st
        for branch in st.get("Branches") or []:
            if isinstance(branch, dict):
                yield from walk_states(branch.get("States"), f"{prefix}{sname}/")
        inner = st.get("ItemProcessor") or st.get("Iterator")
        if isinstance(inner, dict):
            yield from walk_states(inner.get("States"), f"{prefix}{sname}/")


def _choice_rules(rule: dict):
    """Flatten And/Or/Not into leaf rules."""
    for key in ("And", "Or"):
        subs = rule.get(key)
        for sub in subs if isinstance(subs, list) else []:
            if isinstance(sub, dict):
                yield from _choice_rules(sub)
    if isinstance(rule.get("Not"), dict):
        yield from _choice_rules(rule["Not"])
    yield rule


def _jsonata(definition: dict, st: dict) -> bool:
    return st.get("QueryLanguage", definition.get("QueryLanguage")) == "JSONata"


def check_asl(tpl: dict, base: Path) -> tuple[list[dict], list[tuple], dict[str, dict]]:
    out: list[dict] = []
    gates: list[tuple] = []  # (var, op, num, where, machine, linked function ids or None)
    machines: dict[str, dict] = {}
    for name, definition, linked in _state_machines(tpl, base):
        if definition is None:
            out.append(_finding("LOW", "asl.not_parsed", name, "definition not found or not parseable: ASL checks skipped"))
            continue
        machines[name] = definition
        for path, st in walk_states(definition.get("States")):
            where = f"{name}:{path}"
            if st.get("Type") == "Task" and not st.get("Catch"):
                out.append(_finding("MEDIUM", "asl.no_catch", where,
                                    "Task without Catch: a failure ends the execution and nobody is notified"))
            if st.get("Type") != "Choice":
                continue
            if _jsonata(definition, st):
                out.append(_finding("LOW", "asl.jsonata", where, "JSONata Condition: gates not extracted or simulated"))
                continue
            for rule in st.get("Choices") or []:
                for leaf in _choice_rules(rule) if isinstance(rule, dict) else []:
                    var = str(leaf.get("Variable", ""))
                    for key, op in NUMERIC_OPS.items():
                        if key in leaf and var.startswith("$.") and isinstance(leaf[key], (int, float)):
                            gates.append((var[2:].split(".")[-1], op, float(leaf[key]), where, name, linked))
    return out, gates, machines


def check_thresholds(code_gates: list[tuple], asl_gates: list[tuple]) -> list[dict]:
    out = []
    for var in sorted({g[0] for g in asl_gates} & {g[0] for g in code_gates}):
        asl = [g for g in asl_gates if g[0] == var]
        for machine in sorted({g[4] for g in asl}):
            m_gates = [g for g in asl if g[4] == machine]
            linked = m_gates[0][5]
            code = [g for g in code_gates if g[0] == var and (linked is None or g[4] in linked)]
            if not code:
                continue
            places = "; ".join([f"code {var} {op} {num:g} @ {w}" for _, op, num, w, _ in code]
                               + [f"asl {var} {op} {num:g} @ {w}" for _, op, num, w, _, _ in m_gates])
            if len({g[2] for g in code} | {g[2] for g in m_gates}) > 1:
                sev = "HIGH" if linked is not None else "MEDIUM"
                out.append(_finding(sev, "threshold.drift", f"{var} ({machine})",
                                    f"different thresholds for one gate: {places}"))
            else:
                out.append(_finding("INFO", "threshold.duplicated", f"{var} ({machine})",
                                    "gate duplicated in code and ASL (change both together, or let the Choice "
                                    f"read the Lambda's boolean): {places}"))
    return out


# ---------- simulation ----------

def _lookup(path, data: dict):
    """(found, value) for '$.a.b': exact 'a.b' key first, then the last segment 'b'."""
    p = str(path)[2:] if str(path).startswith("$.") else str(path)
    if p in data:
        return True, data[p]
    last = p.split(".")[-1]
    return (True, data[last]) if last in data else (False, None)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _rule_matches(rule: dict, data: dict) -> bool | None:
    """ASL Choice rule evaluation for numeric/boolean/presence tests; None when it cannot be decided."""
    if not isinstance(rule, dict) or any(k in rule and not isinstance(rule[k], list) for k in ("And", "Or")):
        return None  # malformed rule: undetermined, never a crash
    if "And" in rule:
        results = [_rule_matches(r, data) for r in rule["And"]]
        return False if False in results else (None if None in results else True)
    if "Or" in rule:
        results = [_rule_matches(r, data) for r in rule["Or"]]
        return True if True in results else (None if None in results else False)
    if "Not" in rule:
        r = _rule_matches(rule["Not"], data)
        return None if r is None else not r
    found, value = _lookup(rule.get("Variable", ""), data)
    if not found:  # unsupplied is unknown, not "absent" (also for IsPresent)
        return None
    if "IsPresent" in rule:
        return bool(rule["IsPresent"])
    if "IsNumeric" in rule:
        return _is_num(value) == bool(rule["IsNumeric"])
    if "IsBoolean" in rule:
        return isinstance(value, bool) == bool(rule["IsBoolean"])
    if "BooleanEquals" in rule:
        return isinstance(value, bool) and value == rule["BooleanEquals"]
    for key, op in NUMERIC_OPS.items():
        if key in rule or key + "Path" in rule:
            if key in rule:
                limit = rule[key]
            else:
                ok, limit = _lookup(rule[key + "Path"], data)
                if not ok:
                    return None
            if not (_is_num(value) and _is_num(limit)):
                return False
            return COMPARE[op](value, limit)
    return None


def simulate(machines: dict[str, dict], data: dict) -> list[str]:
    lines = []
    for name, definition in machines.items():
        for path, st in walk_states(definition.get("States")):
            if st.get("Type") != "Choice":
                continue
            if _jsonata(definition, st):
                lines.append(f"{name}:{path} -> <JSONata: not simulated>")
                continue
            nxt = st.get("Default", "<no Default: States.NoChoiceMatched>")
            for rule in st.get("Choices") or []:
                verdict = _rule_matches(rule, data) if isinstance(rule, dict) else None
                if verdict is None:
                    nxt = "<undetermined: variable not supplied or rule type not simulated>"
                    break
                if verdict:
                    nxt = rule.get("Next")
                    break
            lines.append(f"{name}:{path} -> {nxt}")
    return lines


# ---------- CLI ----------

def lint(template: Path) -> tuple[list[dict], dict[str, dict]]:
    tpl = load_template(template)
    base = template.parent
    lambda_findings, code_gates = check_lambdas(tpl, base)
    asl_findings, asl_gates, machines = check_asl(tpl, base)
    findings = check_api(tpl) + check_messaging(tpl) + lambda_findings + asl_findings
    findings += check_thresholds(code_gates, asl_gates)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["check"], f["where"]))
    return findings, machines


def _parse_simulate(items: list[str], ap: argparse.ArgumentParser) -> dict:
    data: dict = {}
    for item in items:
        key, sep, raw = item.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep or not key or not raw:
            ap.error(f"--simulate expects name=number|true|false, got {item!r}")
        if raw.lower() in ("true", "false"):
            data[key] = raw.lower() == "true"
            continue
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if not math.isfinite(value):
            ap.error(f"--simulate expects name=number|true|false, got {item!r}")
        data[key] = value
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("template", type=Path)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--simulate", action="append", default=[], metavar="VAR=VALUE",
                    help="evaluate every Choice state with this value (repeatable; number, true or false)")
    args = ap.parse_args(argv)
    data = _parse_simulate(args.simulate, ap)
    if not args.template.is_file():
        ap.error(f"no such template: {args.template}")
    if yaml is None:
        print("error: PyYAML is required: pip install pyyaml", file=sys.stderr)
        return 2
    try:
        findings, machines = lint(args.template)
        routes = simulate(machines, data) if data else []
    except Exception as exc:  # any parse/IO problem is exit 2, never confused with "HIGH found" (1)
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"findings": findings, "simulation": routes}, indent=2))
    else:
        for f in findings:
            print(f"{f['severity']:6} {f['check']:30} {f['where']}\n       {f['message']}")
        for line in routes:
            print(f"SIM    {line}")
        counts = {s: sum(f["severity"] == s for f in findings) for s in SEVERITY_ORDER}
        print("summary: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 1 if any(f["severity"] == "HIGH" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
