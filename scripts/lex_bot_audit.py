"""Audit an Amazon Lex V2 bot export, and optionally its fulfillment Lambda code, for card-data and dialog
risks: card numbers and CVVs collected without slot obfuscation, account intents reachable without the
authentication context, and Lambda code that prints the whole Lex event or the DynamoDB rows it reads.

Input is an unzipped Lex V2 bot export; each locale is audited separately:
Bot/BotLocales/<locale>/Intents/<Intent>/Intent.json, .../Intents/<Intent>/Slots/<Slot>/Slot.json and
.../SlotTypes/<Type>/SlotType.json.

- `load_export`: {locale: {"intents": {name: {"intent", "slots"}}, "types": {...}}}; ValueError on bad input.
- `audit_bot` / `audit_locale`: bot findings.
  HIGH: a sensitive slot (PAN, CVV, PIN, SSN, account number) without DefaultObfuscation; a CVV or PIN
  collected in chat at all; an intent that fulfils with sensitive slots and has no input context. Only the
  authentication intent is exempt: ungated, named as one (Auth, Verify, Login, SignIn, OTP ...), and
  producing a context another intent consumes. Consuming a context alone doesn't make its producer safe.
  ERROR: a custom intent without sample utterances. WARN: last-4 slots, unexplained 3 or 4 digit codes,
  `#ctx.Slot` defaults naming a context no intent outputs, consumed contexts living 5 turns or 120 s or less.
- `audit_lambda_dir`: Lambda findings from the AST only, nothing is imported or run.
  HIGH: print() or a logger call with the event, its slots or session state, or DynamoDB results. The
  event is a parameter named event, intent_request or lex_event, or the first parameter of any function
  whose second is context or ctx (`def handler(evt, context)`).
  ERROR: boto3 `Attr()`/`Key()` conditions joined with `and`/`or` (Python keeps one operand; use & or |).
  WARN: a bare `except:` that swallows, `.scan(FilterExpression=...)` used for a lookup. A .py file that
  doesn't parse is bad input (exit 2), since an unaudited file is not a clean one.
- `name_kind` / `regex_kind`: classify a slot by its names (camelCase tokens) or its regex type.
- CLI: `python lex_bot_audit.py BOT_EXPORT_DIR [--lambda-dir DIR ...] [--json]`

    python lex_bot_audit.py ./bot_export --lambda-dir ./lambda_src
    python lex_bot_audit.py ./bot_export --json > findings.json

Limits: taint tracking is per file and doesn't follow helper calls (`slots = get_slots(event); print(slots)`
is missed), and the name heuristics are tuned for card banking (`PinLocation` reads as a PIN). Treat WARN as
a review prompt.

Exit 0 when there is no HIGH or ERROR, 1 with findings, 2 on bad input. Python 3.10+, standard library only.
Test: python -m pytest -q scripts/test_lex_bot_audit.py
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from dataclasses import asdict, dataclass

EVENT_NAMES = {"event", "intent_request", "lex_event"}
CONTEXT_NAMES = {"context", "ctx", "_context", "lambda_context"}   # Lambda's second handler parameter
AUTH_TOKENS = {"auth", "authenticate", "authentication", "verify", "verification", "login", "logon", "otp",
               "identify", "identity", "signin"}
SENSITIVE_EVENT_KEYS = {"slots", "sessionState", "sessionAttributes", "currentIntent", "inputTranscript",
                        "interpretations", "transcriptions", "intent", "requestAttributes", "proposedNextState",
                        "value", "interpretedValue", "originalValue", "resolvedValues"}
VALUE_PARENTS = {"slots", "sessionAttributes", "requestAttributes"}   # anything below these is user data
ROW_META_KEYS = {"ResponseMetadata", "Count", "ScannedCount", "ConsumedCapacity", "LastEvaluatedKey"}
DDB_READS = {"get_item", "query", "scan", "batch_get_item", "execute_statement"}
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
COND_METHODS = {"eq", "ne", "lt", "lte", "gt", "gte", "begins_with", "between", "is_in", "exists",
                "not_exists", "contains", "attribute_type", "size"}
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "site-packages", ".tox"}
FAILING = {"HIGH", "ERROR"}


@dataclass(frozen=True)
class Finding:
    severity: str
    where: str
    message: str


def _dicts(x) -> list[dict]:
    return [d for d in x if isinstance(d, dict)] if isinstance(x, list) else []


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def tokens(name: str) -> list[str]:
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", str(name or ""))
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Za-z])(\d)|(\d)([A-Za-z])", lambda m: " ".join(g for g in m.groups() if g), s)
    return [t for t in re.split(r"[^a-z0-9]+", s.lower()) if t]


def name_kind(*names: str) -> str | None:
    """Kind from slot/slot-type names (whole tokens only). Last-4 forms map to PARTIAL."""
    for n in names:
        t = tokens(n)
        ts, joined = set(t), "".join(t)
        if "last4" in joined or ("last" in ts and "4" in ts):
            if ts & {"ssn", "account", "card", "pan", "social"}:
                return "PARTIAL"
        if ts & {"cvv", "cvc", "cid", "cvn"} or "securitycode" in joined or ("security" in ts and "code" in ts):
            return "CVV"
        if "pin" in ts:
            return "PIN"
        if "ssn" in ts or "socialsecurity" in joined:
            return "SSN"
        if "pan" in ts or ("card" in ts and ts & {"number", "num", "no", "nr"}):
            return "PAN"
        if "iban" in ts or ("routing" in ts and ts & {"number", "num", "no"}) or \
                ("account" in ts and ts & {"number", "num", "no"}):
            return "ACCOUNT"
    return None


def regex_kind(pattern: str, *names: str) -> str | None:
    p = (pattern or "").strip()
    p = p[1:] if p.startswith("^") else p
    p = p[:-1] if p.endswith("$") else p
    m = re.fullmatch(r"(?:\[0-9\]|\\d)\{(\d+)(?:,(\d+))?\}", p)
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    if 13 <= lo and hi <= 19:
        return "PAN"
    if 3 <= lo and hi <= 4:
        hint = set().union(*(set(tokens(n)) for n in names)) & {"code", "sec", "security", "verify", "verification"}
        return "CVV" if hint else "SHORTCODE"
    return None


def _load(path: str) -> dict:
    with open(path, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _locale(path: str, root: str) -> str:
    parts = os.path.relpath(path, root).replace("\\", "/").split("/")
    if "BotLocales" in parts[:-1]:
        return parts[parts.index("BotLocales") + 1]
    if len(parts) >= 3 and parts[1] in ("Intents", "SlotTypes"):   # root is the BotLocales dir itself
        return parts[0]
    return "-"


def load_export(root: str) -> dict[str, dict]:
    """{locale: {"intents": {name: {"intent", "slots"}}, "types": {name_or_id: SlotType}}}"""
    if not os.path.isdir(root):
        raise ValueError(f"{root} is not a directory")
    locales: dict[str, dict] = {}
    slots_by_dir: dict[str, list] = {}
    intent_dirs: list[tuple[str, str, dict]] = []
    for dirpath, _, files in os.walk(root):
        for f in files:
            p = os.path.join(dirpath, f)
            loc = locales.setdefault(_locale(p, root), {"intents": {}, "types": {}})
            if f == "Intent.json":
                intent_dirs.append((_locale(p, root), dirpath, _load(p)))
            elif f == "SlotType.json":
                d = _load(p)
                for key in (d.get("name"), d.get("slotTypeId"), os.path.basename(dirpath)):
                    if isinstance(key, str) and key:
                        loc["types"][key] = d
            elif f == "Slot.json":
                slots_by_dir.setdefault(os.path.dirname(os.path.dirname(dirpath)), []).append(_load(p))
    for loc, dirpath, d in intent_dirs:
        name = str(d.get("name") or os.path.basename(dirpath))
        locales[loc]["intents"][name] = {"intent": d, "slots": slots_by_dir.get(dirpath, []) + _dicts(d.get("slots"))}
    locales = {k: v for k, v in locales.items() if v["intents"]}
    if not locales:
        raise ValueError(f"no Intent.json found under {root}")
    return locales


def _slot_kind(slot: dict, types: dict) -> str | None:
    tname = str(slot.get("slotTypeName") or slot.get("slotTypeId") or "")
    stype = types.get(tname) or {}
    sname = str(slot.get("name") or "")
    by_name = name_kind(sname, tname, str(stype.get("name") or ""))
    if by_name:
        return by_name
    pattern = ((stype.get("valueSelectionSetting") or {}).get("regexFilter") or {}).get("pattern", "")
    return regex_kind(str(pattern), sname, tname)


def _defaults(slot: dict) -> list[str]:
    spec = (slot.get("valueElicitationSetting") or {}).get("defaultValueSpecification") or {}
    return [str(d.get("defaultValue") or "") for d in _dicts(spec.get("defaultValueList"))]


def audit_locale(loc: str, intents: dict, types: dict) -> list[Finding]:
    out: list[Finding] = []
    pre = "" if loc == "-" else f"{loc}/"
    producers: dict[str, list[tuple[str, dict]]] = {}
    for name, rec in intents.items():
        for ctx in _dicts(rec["intent"].get("outputContexts")):
            producers.setdefault(str(ctx.get("name") or ""), []).append((name, ctx))
    consumers: dict[str, set] = {}
    for name, rec in intents.items():
        for c in _dicts(rec["intent"].get("inputContexts")):
            consumers.setdefault(str(c.get("name") or ""), set()).add(name)

    for name, rec in sorted(intents.items()):
        it = rec["intent"]
        builtin = bool(it.get("parentIntentSignature")) or name == "FallbackIntent"
        if not builtin and not _dicts(it.get("sampleUtterances")):
            out.append(Finding("ERROR", pre + name, "custom intent has no sample utterances (locale build fails)"))
        kinds = set()
        for slot in rec["slots"]:
            where = f"{pre}{name}.{slot.get('name') or '?'}"
            kind = _slot_kind(slot, types)
            obf = (slot.get("obfuscationSetting") or {}).get("obfuscationSettingType") == "DefaultObfuscation"
            if kind in ("PARTIAL", "SHORTCODE"):
                what = "partial identifier (last 4)" if kind == "PARTIAL" else "3-4 digit code (PIN/CVV?)"
                out.append(Finding("WARN", where, f"{what}{'' if obf else ' without obfuscation'}; review"))
            elif kind:
                kinds.add(kind)
                if not obf:
                    out.append(Finding("HIGH", where, f"{kind} slot without DefaultObfuscation: value lands in "
                                       "conversation logs and CloudWatch in clear"))
                if kind in ("CVV", "PIN"):
                    out.append(Finding("HIGH", where, f"{kind} collected in chat; PCI DSS forbids retaining sensitive "
                                       "authentication data. Use a PCI-scoped payment page or a tokenised flow"))
            for dv in _defaults(slot):
                m = re.fullmatch(r"#([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)", dv)
                if m and m.group(1) not in producers:
                    out.append(Finding("WARN", where, f"default '{dv}' names context '{m.group(1)}' that no intent "
                                       "outputs (fine only if a Lambda activates it)"))
        ungated = not _dicts(it.get("inputContexts"))
        name_tokens = tokens(name)
        # ponytail: the authentication step is recognised by its name; an intent with another name that only
        # produces a consumed context (MakePayment -> ShowReceipt) is still reported
        joined = "".join(name_tokens)
        named_auth = bool(set(name_tokens) & AUTH_TOKENS) or "signin" in joined or "login" in joined
        auth_step = ungated and named_auth and any(consumers.get(str(c.get("name") or ""), set()) - {name}
                                                   for c in _dicts(it.get("outputContexts")))
        if kinds and (it.get("fulfillmentCodeHook") or {}).get("enabled") and ungated and not auth_step:
            out.append(Finding("HIGH", pre + name, f"fulfils with {'/'.join(sorted(kinds))} slots but has no input "
                               "context: callable without authentication, so values can be guessed (gate it with "
                               "the auth context and limit attempts server-side)"))
    for cname, plist in sorted(producers.items()):
        if cname not in consumers:
            continue
        for by, ctx in plist:
            turns, secs = _int(ctx.get("turnsToLive")), _int(ctx.get("timeToLiveInSeconds"))
            if (turns is not None and turns <= 5) or (secs is not None and secs <= 120):
                out.append(Finding("WARN", f"{pre}{by}->{cname}", f"context lives {turns} turns / {secs} s; the "
                                   "consuming intent becomes unreachable after that"))
    return out


def audit_bot(locales: dict) -> list[Finding]:
    return [f for loc, d in sorted(locales.items()) for f in audit_locale(loc, d["intents"], d["types"])]


class _LambdaVisitor(ast.NodeVisitor):
    def __init__(self, where: str, tree: ast.AST):
        self.where = where
        self.out: list[Finding] = []
        self.cond_names = {"Attr", "Key"}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("dynamodb.conditions"):
                self.cond_names |= {a.asname or a.name for a in n.names if a.name in ("Attr", "Key")}
        self.event_alias, self.row_names = set(EVENT_NAMES), set()
        for n in ast.walk(tree):   # def handler(evt, context): evt is the event whatever it is called
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                params = [a.arg for a in n.args.posonlyargs + n.args.args]
                params = params[1:] if params[:1] in (["self"], ["cls"]) else params
                if len(params) >= 2 and params[1] in CONTEXT_NAMES:
                    self.event_alias.add(params[0])
        for _ in range(2):  # two passes so aliases of aliases resolve
            for n in ast.walk(tree):
                if isinstance(n, ast.Assign):
                    targets = [t.id for t in n.targets if isinstance(t, ast.Name)]
                    if self._leaks_event(n.value):
                        self.event_alias.update(targets)
                    if self._is_ddb_read(n.value) or self._row_expr(n.value):
                        self.row_names.update(targets)

    def _at(self, node: ast.AST) -> str:
        return f"{self.where}:{getattr(node, 'lineno', '?')}"

    @staticmethod
    def _is_ddb_read(node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in DDB_READS

    @staticmethod
    def _access(node: ast.AST) -> tuple[ast.AST, list]:
        """(root node, keys leaf-first) for x['a']['b'] / x.get('a') chains."""
        keys = []
        while True:
            if isinstance(node, ast.Subscript):
                k = node.slice
                keys.append(k.value if isinstance(k, ast.Constant) else None)
                node = node.value
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                keys.append(node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None)
                node = node.func.value
            else:
                return node, keys

    def _leaks_event(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.event_alias
        root, keys = self._access(node)
        if keys and isinstance(root, ast.Name) and root.id in self.event_alias:
            leaf = keys[0]
            # leaf judged, not the path: event['sessionState']['intent']['name'] is harmless
            return leaf is None or leaf in SENSITIVE_EVENT_KEYS or any(k in VALUE_PARENTS for k in keys[1:])
        if isinstance(node, ast.Call):
            f = node.func
            fname = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if fname in ("dumps", "str", "repr", "format", "pformat"):
                return any(self._leaks_event(a) for a in list(node.args) + [k.value for k in node.keywords])
            return False
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.Tuple, ast.List)):
            return any(self._leaks_event(c) for c in ast.iter_child_nodes(node))
        return False

    def _row_expr(self, node: ast.AST) -> bool:
        """DynamoDB result data (not metadata) in an expression: rows, rows['Items'], f'{rows}', dumps(rows)."""
        if isinstance(node, ast.Name):
            return node.id in self.row_names
        if self._is_ddb_read(node):
            return True
        root, keys = self._access(node)
        if keys and isinstance(root, ast.Name) and root.id in self.row_names:
            return not any(k in ROW_META_KEYS for k in keys)
        if isinstance(node, ast.Call):
            f = node.func
            fname = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if fname in ("dumps", "str", "repr", "format", "pformat"):
                return any(self._row_expr(a) for a in list(node.args) + [k.value for k in node.keywords])
            return False  # len(rows) etc.
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.Tuple, ast.List)):
            return any(self._row_expr(c) for c in ast.iter_child_nodes(node))
        return False

    def _leaks_rows(self, node: ast.AST) -> bool:
        return self._row_expr(node)

    def _is_condition(self, node: ast.AST) -> bool:
        """A call chain rooted at Attr(...)/Key(...) (or an alias), e.g. Attr('a').eq(1).__and__ excluded."""
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        if isinstance(node, ast.Call):
            f = node.func
            return (isinstance(f, ast.Name) and f.id in self.cond_names) or \
                (isinstance(f, ast.Attribute) and f.attr in ("Attr", "Key"))
        return False

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        is_print = isinstance(f, ast.Name) and f.id == "print"
        is_log = isinstance(f, ast.Attribute) and f.attr in LOG_METHODS and not (
            isinstance(f.value, ast.Name) and f.value.id in ("math", "np", "numpy", "warnings"))
        if is_print or is_log:
            args = list(node.args)
            if any(self._leaks_event(a) for a in args):
                self.out.append(Finding("HIGH", self._at(node), "logs the Lex event / slots (card number, CVV, ZIP)"))
            elif any(self._leaks_rows(a) for a in args):
                self.out.append(Finding("HIGH", self._at(node), "logs DynamoDB results (stored card data, CVV, balances)"))
        if isinstance(f, ast.Attribute) and f.attr == "scan" and any(k.arg == "FilterExpression" for k in node.keywords):
            self.out.append(Finding("WARN", self._at(node), "DynamoDB scan used for a lookup: full-table read, 1 MB "
                                    "pages not followed; use a GSI + query"))
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if sum(self._is_condition(v) for v in node.values) >= 2:   # both sides rooted at Attr/Key: no p.exists() FPs
            op = "and" if isinstance(node.op, ast.And) else "or"
            self.out.append(Finding("ERROR", self._at(node), f"boto3 conditions joined with `{op}` keep only one "
                                    f"operand; use {'&' if op == 'and' else '|'}"))
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None and not any(isinstance(s, ast.Raise) for s in node.body):
            self.out.append(Finding("WARN", self._at(node), "bare except swallows errors (permissions, throttling) "
                                    "and turns them into 'no match'"))
        self.generic_visit(node)


def audit_lambda_dir(root: str) -> list[Finding]:
    if not os.path.isdir(root):
        raise ValueError(f"{root} is not a directory")
    out: list[Finding] = []
    label = os.path.basename(os.path.normpath(root))
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.endswith((".dist-info", ".egg-info")))
        for f in sorted(files):
            if not f.endswith(".py"):
                continue
            p = os.path.join(dirpath, f)
            where = f"{label}/{os.path.relpath(p, root)}".replace("\\", "/")
            try:
                with open(p, "rb") as fh:
                    tree = ast.parse(fh.read(), filename=p)  # bytes: honours PEP 263 coding cookies
            except (SyntaxError, ValueError) as exc:   # an unaudited file must not read as a clean one
                raise ValueError(f"{where}: cannot parse ({exc.__class__.__name__}: {exc}); fix it, or move vendored "
                                 "code under site-packages/") from exc
            v = _LambdaVisitor(where, tree)
            v.visit(tree)
            out.extend(v.out)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit a Lex V2 bot export (and Lambda code) for card-data risks.")
    ap.add_argument("bot_export", help="unzipped Lex V2 bot export directory")
    ap.add_argument("--lambda-dir", action="append", default=[], help="fulfilment Lambda source dir (repeatable)")
    ap.add_argument("--json", action="store_true", help="print findings as JSON")
    args = ap.parse_args(argv)
    try:
        locales = load_export(args.bot_export)
        findings = audit_bot(locales)
        for d in args.lambda_dir:
            findings += audit_lambda_dir(d)
    except Exception as exc:  # bad input of any shape -> exit 2, never a traceback that looks like "findings"
        print(f"error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 2
    order = {"HIGH": 0, "ERROR": 1, "WARN": 2}
    findings.sort(key=lambda x: (order.get(x.severity, 9), x.where))
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        n_int = sum(len(d["intents"]) for d in locales.values())
        print(f"locales={len(locales)} intents={n_int} findings={len(findings)}")
        for f in findings:
            print(f"{f.severity:5} {f.where}: {f.message}")
    return 1 if any(f.severity in FAILING for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
