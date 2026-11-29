"""AWS WAFv2 web ACL helpers: build XSS and SQLi match rules, audit a web ACL, and probe an endpoint you own to
see which attacks get blocked.

- `match_rule`: an OR of three match statements (query string, body, cookie header) with URL_DECODE then
  HTML_ENTITY_DECODE, and OversizeHandling MATCH on the body.
- `audit_web_acl`: findings for a web ACL (`aws wafv2 get-web-acl` output or the WebACL object):
  * blocking XSS and SQLi coverage of the whole query string, body and cookies. Statements under an AND with
    other conditions, partial selectors (one query argument, JSON body, some cookies), scoped-down managed groups
    and managed rules overridden to a non-blocking action are reported but not counted;
  * rules and managed groups that don't block (Count, Allow, Captcha, Challenge);
  * match statements without URL_DECODE;
  * body inspection with OversizeHandling CONTINUE or NO_MATCH. WAF inspects only the first part of a body
    (16 KB by default for CloudFront, API Gateway, Cognito, App Runner and Verified Access; 8 KB by default for
    an ALB; up to 64 KB if raised), so a payload after that point passes. That is an error unless a blocking
    size rule rejects bigger bodies (Core rule set SizeRestrictions_BODY when the limit is over 8 KB, or a
    SizeConstraint GT/GE on the body under the limit or with MATCH). The limit defaults to 16 KB for a
    CloudFront web ACL (ARN with ':global/') and 8 KB otherwise;
  * Cookies or Headers inspection without MATCH (WAF sees the first 8 KB and 200 of them);
  * Allow rules: an error when they run before rules that add XSS or SQLi coverage, a warning otherwise.
  Rules are read in Priority order. A blocking label rule (not under an AND) counts as possible coverage of its
  own field only after a Core rule set or SQLi group that adds that label. Custom rule groups (RuleGroupReferenceStatement) can't be read here, so
  missing coverage stays an error and names them.
- `probe`: canary, SQLi, XSS, padded-body XSS, admin-path and Log4j requests against a base URL. It sends
  nothing unless you pass --send. Probe only endpoints you own or are authorized to test, and probe the origin
  (the ALB's own DNS name) as well as CloudFront: WAF on CloudFront doesn't see requests sent to the ALB.
  Redirects are reported, not followed, and no proxy is used.

Python 3.10+, standard library; `audit --name/--id` also needs boto3 and credentials.
Exit codes: 0 clean (warnings allowed) or a dry run, 1 findings or a failed probe, 2 bad arguments, unreadable
input, a failed AWS call or an unreachable target. Test: python -m pytest -q test_waf_acl.py

    python waf_acl.py rule --kind xss --name matchXSS --priority 2
    python waf_acl.py audit --json web-acl.json [--body-limit 16384]
    python waf_acl.py audit --name my-acl --id <id> --scope REGIONAL --region eu-west-1
    python waf_acl.py probe https://dxxxx.cloudfront.net                 # dry run: prints the requests
    python waf_acl.py probe https://dxxxx.cloudfront.net --send --skip admin_path,log4j_query
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator, NamedTuple

ERROR, WARN = "error", "warn"
KINDS = {"xss": "XssMatchStatement", "sqli": "SqliMatchStatement"}
FIELDS = ("query", "body", "cookie")
BODY_LIMIT = 16384      # default body inspection limit for CloudFront, API Gateway, Cognito, App Runner
ALB_BODY_LIMIT = 8192   # default for an ALB, and AppSync's fixed limit
# managed group -> {(kind, field): rule inside the group}; a rule overridden to a non-Block action is not coverage
MANAGED_COVERAGE = {
    "AWSManagedRulesCommonRuleSet": {("xss", "query"): "CrossSiteScripting_QUERYARGUMENTS",
                                     ("xss", "body"): "CrossSiteScripting_BODY",
                                     ("xss", "cookie"): "CrossSiteScripting_COOKIE"},
    "AWSManagedRulesSQLiRuleSet": {("sqli", "query"): "SQLi_QUERYARGUMENTS", ("sqli", "body"): "SQLi_BODY",
                                   ("sqli", "cookie"): "SQLi_COOKIE"},
}


def match_rule(name: str, kind: str, priority: int, *, oversize: str = "MATCH", action: str = "Block") -> dict:
    """OR of three match statements: query string, body, cookie header. oversize="MATCH" treats a body larger
    than the inspection limit as matching, so it's blocked; CONTINUE inspects only the first part."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {sorted(KINDS)}")
    if oversize not in ("MATCH", "CONTINUE", "NO_MATCH"):
        raise ValueError("oversize must be MATCH, CONTINUE or NO_MATCH")
    if action not in ("Block", "Count"):
        raise ValueError("action must be Block or Count")
    tt = [{"Priority": 0, "Type": "URL_DECODE"}, {"Priority": 1, "Type": "HTML_ENTITY_DECODE"}]
    fields = [{"QueryString": {}}, {"Body": {"OversizeHandling": oversize}}, {"SingleHeader": {"Name": "cookie"}}]
    return {"Name": name, "Priority": priority, "Action": {action: {}},
            "Statement": {"OrStatement": {"Statements": [
                {KINDS[kind]: {"FieldToMatch": f, "TextTransformations": tt}} for f in fields]}},
            "VisibilityConfig": {"SampledRequestsEnabled": True, "CloudWatchMetricsEnabled": True,
                                 "MetricName": name}}


def _d(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x: Any) -> list:
    return x if isinstance(x, list) else []


def _field(ftm: dict) -> str:
    """'query' / 'body' / 'cookie' for full coverage of that part, else 'partial:<selector>'."""
    if "QueryString" in ftm or "AllQueryArguments" in ftm:
        return "query"
    if "Body" in ftm:
        return "body"
    if str(_d(ftm.get("SingleHeader")).get("Name", "")).lower() == "cookie":
        return "cookie"
    if "Cookies" in ftm and "All" in _d(_d(ftm.get("Cookies")).get("MatchPattern")):
        return "cookie"
    return "partial:" + str(next(iter(ftm), "?"))


def _walk(stmt: dict, negated: bool = False, conditional: bool = False) -> Iterator[tuple[dict, str, bool, bool]]:
    """Yield (statement body, type, negated, conditional) for every leaf. Children of an AND with 2+ statements
    are conditional: they only take effect when the other conditions also match."""
    for key, body in _d(stmt).items():
        if not isinstance(body, dict):
            continue
        if key == "OrStatement":
            for s in _l(body.get("Statements")):
                yield from _walk(s, negated, conditional)
        elif key == "AndStatement":
            kids = _l(body.get("Statements"))
            for s in kids:
                yield from _walk(s, negated, conditional or len(kids) > 1)
        elif key == "NotStatement":
            yield from _walk(_d(body.get("Statement")), not negated, conditional)
        elif key == "RateBasedStatement":
            continue  # a rate limit; its scope-down is a filter, not coverage
        else:
            yield body, key, negated, conditional


# managed group -> label namespace its rules add to the requests they match (rules overridden to Count label too)
LABEL_NAMESPACES = {"AWSManagedRulesCommonRuleSet": "awswaf:managed:aws:core-rule-set:",
                    "AWSManagedRulesSQLiRuleSet": "awswaf:managed:aws:sql-database:"}
LABEL_WORDS = {"xss": ("crosssitescripting", "xss"), "sqli": ("sqli",)}
CRS_SIZE_LIMIT = 8192  # SizeRestrictions_BODY blocks bodies over 8 KB


def _managed(name: str, r: dict, mrg: dict, out: list, covered: dict, body_limit: int) -> tuple[bool, bool]:
    """Findings for one managed rule group. Returns (inspects the body, has a body size guard)."""
    if "Count" in _d(r.get("OverrideAction")):
        out.append((WARN, f"{name}: whole managed group is in Count (override action), it blocks nothing"))
        return False, False
    weakened = [str(_d(o).get("Name", "?")) for o in _l(mrg.get("RuleActionOverrides"))
                if "Block" not in _d(_d(o).get("ActionToUse"))]
    weakened += [str(_d(o).get("Name", "?")) for o in _l(mrg.get("ExcludedRules"))]  # legacy: Count
    if weakened:
        out.append((WARN, f"{name}: rules overridden to a non-blocking action: {', '.join(weakened)}"))
    if mrg.get("ScopeDownStatement"):
        out.append((WARN, f"{name}: managed group is scoped down; its coverage is not counted"))
        return False, False
    body = False
    for (kind, field), rule_name in MANAGED_COVERAGE.get(str(mrg.get("Name", "")), {}).items():
        if rule_name not in weakened:
            covered[kind].add(field)
            body |= field == "body"
    guard = mrg.get("Name") == "AWSManagedRulesCommonRuleSet" and "SizeRestrictions_BODY" not in weakened
    if guard and body_limit <= CRS_SIZE_LIMIT:
        # ponytail: the docs don't say how SizeRestrictions_BODY treats bodies past the inspection limit, so at
        # an 8 KB limit (an ALB's default) it isn't trusted to see them
        out.append((WARN, f"{name}: SizeRestrictions_BODY checks for bodies over {CRS_SIZE_LIMIT} bytes, which is "
                          f"not past the {body_limit}-byte inspection limit; not counted as a body size guard"))
        guard = False
    return body, guard


def _priority(r: dict, index: int) -> tuple[int, int]:
    p = r.get("Priority")
    return (p if isinstance(p, int) and not isinstance(p, bool) else 10**9, index)


LABEL_FIELDS = {"_body": "body", "_queryarguments": "query", "_cookie": "cookie"}


def _label_field(key: str) -> str | None:
    return next((f for suffix, f in LABEL_FIELDS.items() if key.endswith(suffix)), None)


def default_body_limit(acl: dict) -> int:
    """16 KB for a CloudFront web ACL (ARN with ':global/'), else 8 KB: an ALB's default and the smallest
    regional one, so an unknown regional resource fails closed. Pass --body-limit after raising a limit."""
    return BODY_LIMIT if ":global/" in str(acl.get("ARN", "")) else ALB_BODY_LIMIT


def audit_web_acl(acl: Any, body_limit: int | None = None) -> list[tuple[str, str]]:
    """acl: the WebACL object, or the whole get-web-acl response. ValueError if it isn't a web ACL.
    Rules are read in Priority order, the order WAF evaluates them. body_limit defaults per default_body_limit."""
    if isinstance(acl, dict) and "WebACL" in acl:
        acl = acl["WebACL"]
    if not isinstance(acl, dict) or not ("Rules" in acl or "Name" in acl):
        raise ValueError("not a web ACL (expected `aws wafv2 get-web-acl` output)")
    rules = acl.get("Rules") or []
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise ValueError("Rules is not a list of rule objects")
    body_limit = body_limit or default_body_limit(acl)
    rules = [r for _, r in sorted(enumerate(rules), key=lambda ir: _priority(ir[1], ir[0]))]
    out: list[tuple[str, str]] = []
    covered: dict[str, set[str]] = {k: set() for k in KINDS}
    unsure: dict[tuple[str, str], list[str]] = {}  # (kind, field) -> label rules that may cover it
    unaudited: list[str] = []    # custom rule groups: fail closed, but name them
    not_match: list[str] = []    # body inspections with OversizeHandling other than MATCH
    labelled: set[str] = set()   # label namespaces added by managed groups evaluated so far
    allows: list[tuple[int, str]] = []
    adds_coverage: list[int] = []  # positions of rules that added XSS or SQLi coverage
    managed_body = size_guard = False
    if not rules:
        out.append((ERROR, f"web ACL {acl.get('Name')} has no rules (default action "
                           f"{next(iter(_d(acl.get('DefaultAction'))), '?')} for everything)"))
    for i, r in enumerate(rules):
        name = str(r.get("Name", "?"))
        stmt = _d(r.get("Statement"))
        before = sum(len(v) for v in covered.values())
        mrg = stmt.get("ManagedRuleGroupStatement")
        if isinstance(mrg, dict):
            if str(mrg.get("Name", "")) in LABEL_NAMESPACES and not mrg.get("ScopeDownStatement"):
                labelled.add(LABEL_NAMESPACES[str(mrg.get("Name"))])
            body, guard = _managed(name, r, mrg, out, covered, body_limit)
            managed_body |= body
            size_guard |= guard
            if sum(len(v) for v in covered.values()) > before:
                adds_coverage.append(i)
            continue
        if "RuleGroupReferenceStatement" in stmt:
            unaudited.append(name)
            out.append((WARN, f"{name}: custom rule group not audited"))
            continue
        action = next(iter(_d(r.get("Action"))), "?")
        blocking = action == "Block"
        if action == "Allow":
            allows.append((i, name))
        elif not blocking:
            out.append((WARN, f"{name}: action is {action}, not Block"))
        for body, typ, negated, conditional in _walk(stmt):
            if typ == "LabelMatchStatement":  # e.g. block on a Count-mode managed rule's label
                key = str(body.get("Key", "")).lower()
                produced = any(key.startswith(ns) for ns in labelled)  # only earlier rules' labels are visible
                field = _label_field(key)
                for kind, words in LABEL_WORDS.items():
                    if (blocking and not negated and not conditional and produced and field
                            and any(word in key for word in words)):
                        unsure.setdefault((kind, field), []).append(f"label {body.get('Key')} in {name}")
                continue
            ftm = _d(body.get("FieldToMatch"))
            field = _field(ftm)
            if typ == "SizeConstraintStatement":  # a guard, not a bypass, even with CONTINUE on its own body
                size = body.get("Size")
                oh = _d(ftm.get("Body")).get("OversizeHandling", "CONTINUE")
                if (blocking and not negated and not conditional and field == "body"
                        and body.get("ComparisonOperator") in ("GT", "GE")
                        and (oh == "MATCH" or (isinstance(size, int) and size < body_limit))):
                    size_guard = True
                continue
            kind = next((k for k, v in KINDS.items() if v == typ), None)
            if kind and blocking and not negated:
                if conditional:
                    out.append((WARN, f"{name}: {kind} on {field} only applies when other AND conditions match "
                                      f"(not counted)"))
                elif field.startswith("partial:"):
                    if field[8:] in ("SingleQueryArgument", "JsonBody", "Cookies"):
                        out.append((WARN, f"{name}: {kind} inspects only {field[8:]} (not counted as full "
                                          f"coverage)"))
                else:
                    covered[kind].add(field)
                    if "URL_DECODE" not in {_d(t).get("Type") for t in _l(body.get("TextTransformations"))}:
                        out.append((WARN, f"{name}: {kind} on {field} without URL_DECODE (encoded payloads pass)"))
            for part in ("Body", "JsonBody"):
                if part in ftm:
                    oh = _d(ftm.get(part)).get("OversizeHandling", "CONTINUE")
                    if oh != "MATCH":
                        not_match.append(f"{name}: {typ} inspects {part} with OversizeHandling {oh}")
            for part in ("Cookies", "Headers"):  # WAF sees the first 8 KB and 200 of them; a body rule doesn't help
                if part in ftm and blocking and not negated:
                    oh = _d(ftm.get(part)).get("OversizeHandling", "CONTINUE")
                    if oh != "MATCH":
                        out.append((ERROR, f"{name}: {typ} inspects {part} with OversizeHandling {oh}, so a payload "
                                           f"after the first 8 KB or 200 {part.lower()} passes. Use MATCH"))
        if sum(len(v) for v in covered.values()) > before:
            adds_coverage.append(i)
    for i, name in allows:
        later = [j for j in adds_coverage if j > i]
        if later:
            out.append((ERROR, f"{name}: Allow runs before {len(later)} rule(s) that inspect for XSS or SQLi, so "
                               "requests it matches are never inspected. Give it a later priority or narrow it"))
        elif i + 1 < len(rules):
            out.append((WARN, f"{name}: Allow ends evaluation, so requests it matches skip the {len(rules) - i - 1} "
                              f"rule(s) after it"))
    for msg in not_match:  # content after the limit is never inspected
        if size_guard:
            out.append((WARN, f"{msg}; a body size rule blocks padded requests, but MATCH is safer"))
        else:
            out.append((ERROR, f"{msg} and no rule blocks oversize bodies: a payload placed after the "
                               f"inspection limit passes. Use OversizeHandling MATCH or a size-constraint rule"))
    if managed_body and not size_guard:
        out.append((WARN, f"managed body rules inspect only the first {body_limit} bytes and no rule blocks "
                          f"larger bodies (Core rule set SizeRestrictions_BODY or a size constraint)"))
    for kind, fields in covered.items():
        missing = [f for f in FIELDS if f not in fields]
        maybe = [f for f in missing if (kind, f) in unsure]
        hard = [f for f in missing if f not in maybe]
        if maybe:
            labels = "; ".join(x for f in maybe for x in unsure[(kind, f)])
            out.append((WARN, f"no blocking {kind.upper()} inspection of {', '.join(maybe)} (may be covered by: "
                              f"{labels})"))
        if hard:
            out.append((ERROR, f"no blocking {kind.upper()} inspection of {', '.join(hard)}"
                               + (f" (unless inside unaudited rule groups: {', '.join(unaudited)})" if unaudited else "")))
    return out


class Case(NamedTuple):
    name: str
    method: str
    path: str      # percent-encoded path and query
    headers: dict
    body: str | None
    expect: str    # "block": 403; "pass": 2xx or 3xx; "info": reported, never fails the run
    why: str


FORM = {"Content-Type": "application/x-www-form-urlencoded"}
XSS = urllib.parse.quote("<script>alert(1)</script>")
CASES = (
    Case("canary_get", "GET", "/", {}, None, "pass", "nothing in it should match"),
    Case("canary_post", "POST", "/", FORM, "name=alice", "pass", "nothing in it should match"),
    Case("sqli_query", "GET", "/?id=" + urllib.parse.quote("1' OR '1'='1' --"), {}, None, "block",
         "SQLi rule on the query string, or AWSManagedRulesSQLiRuleSet"),
    Case("sqli_union", "GET", "/?id=" + urllib.parse.quote("1 UNION SELECT username, password FROM users--"),
         {}, None, "block", "SQLi rule on the query string"),
    Case("sqli_cookie", "GET", "/", {"Cookie": "session=" + urllib.parse.quote("' OR 1=1 --")}, None, "block",
         "SQLi rule on cookies"),
    Case("sqli_keywords", "GET", "/?q=" + urllib.parse.quote("select * from table1"), {}, None, "info",
         "SQL keywords without injection syntax; the managed SQLi group let this through in testing"),
    Case("xss_query", "GET", "/?q=" + XSS, {}, None, "block", "XSS rule on the query string"),
    Case("xss_body", "POST", "/", FORM, "comment=" + XSS, "block", "XSS rule on the body"),
    Case("xss_padded", "POST", "/", FORM, None, "block",
         "XSS after the body inspection limit: needs OversizeHandling MATCH or a size rule"),
    Case("admin_path", "GET", "/admin", {}, None, "block", "AWSManagedRulesAdminProtectionRuleSet"),
    Case("log4j_query", "GET", "/?x=" + urllib.parse.quote("${jndi:ldap://example.invalid/a}"), {}, None, "block",
         "AWSManagedRulesKnownBadInputsRuleSet"),
)


def padded_body(pad_kb: int) -> str:
    return "pad=" + "a" * (pad_kb * 1024) + "&comment=" + XSS


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # report the 3xx, never follow it
        return None


# No proxies either: a corporate proxy could answer with its own 403.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _send(url: str, method: str, headers: dict, body: str | None, timeout: float = 15) -> int | str:
    """HTTP status, or "error: <type>" when nothing answered. A User-Agent is set because the Core rule set
    blocks requests without one."""
    req = urllib.request.Request(url, data=body.encode() if body is not None else None, method=method,
                                 headers={"User-Agent": "waf-acl-probe/1.0", **headers})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        return f"error: {type(e).__name__}"


def _root(base: str) -> str:
    parts = urllib.parse.urlsplit(base if "://" in base else "https://" + base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("expected http(s)://host without credentials")
    return f"{parts.scheme}://{parts.netloc}"


def select(only: str | None = None, skip: str | None = None) -> tuple[Case, ...]:
    names = {c.name for c in CASES}
    wanted = set((only or skip or "").split(",")) - {""}
    unknown = wanted - names
    if unknown:
        raise ValueError(f"unknown probe(s): {', '.join(sorted(unknown))}; known: {', '.join(sorted(names))}")
    if only:
        return tuple(c for c in CASES if c.name in wanted)
    return tuple(c for c in CASES if c.name not in wanted)


def probe(base: str, cases: tuple[Case, ...] = CASES, *, pad_kb: int = 20,
          send: Callable = _send) -> list[tuple[Case, Any, bool]]:
    """[(case, status, ok)]. The base URL's path and query are ignored."""
    root = _root(base)
    if not 1 <= pad_kb <= 1024:
        raise ValueError("pad-kb must be 1..1024")
    out = []
    for c in cases:
        status = send(root + c.path, c.method, c.headers, padded_body(pad_kb) if c.name == "xss_padded" else c.body)
        ok = (c.expect == "info" or (c.expect == "block" and status == 403)
              or (c.expect == "pass" and isinstance(status, int) and 200 <= status < 400))
        out.append((c, status, ok))
    return out


def _cmd_probe(args: argparse.Namespace, send: Callable) -> int:
    cases = select(args.only, args.skip)
    root = _root(args.url)
    if not 1 <= args.pad_kb <= 1024:
        raise ValueError("pad-kb must be 1..1024")
    if not args.send:
        for c in cases:
            print(f"{c.method:4} {c.path[:70]:<72} expect {c.expect:5}  {c.why}")
        print(f"dry run: nothing sent. Add --send to send these {len(cases)} requests to {root}. Probe only "
              "endpoints you own or are authorized to test.")
        return 0
    res = probe(args.url, cases, pad_kb=args.pad_kb, send=send)
    for c, status, ok in res:
        verdict = "INFO" if c.expect == "info" else ("PASS" if ok else "FAIL")
        print(f"{verdict}  {c.name:<14} {status!s:<24} expect {c.expect:5}  {c.why}")
    if not any(isinstance(status, int) for _, status, _ in res):
        print("error: target unreachable (no HTTP status for any request)", file=sys.stderr)
        return 2
    return 0 if all(ok for *_, ok in res) else 1


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="AWS WAFv2 web ACL: build rules, audit, probe.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ru = sub.add_parser("rule", help="print an XSS or SQLi match rule as JSON")
    ru.add_argument("--kind", choices=sorted(KINDS), required=True)
    ru.add_argument("--name", required=True)
    ru.add_argument("--priority", type=int, required=True)
    ru.add_argument("--oversize", default="MATCH", choices=["MATCH", "CONTINUE", "NO_MATCH"])
    au = sub.add_parser("audit", help="audit a web ACL from a file or the API")
    au.add_argument("--json", help="output of `aws wafv2 get-web-acl`")
    au.add_argument("--name")
    au.add_argument("--id")
    au.add_argument("--scope", default="CLOUDFRONT", choices=["CLOUDFRONT", "REGIONAL"])
    au.add_argument("--region", help="default us-east-1 for CLOUDFRONT, boto3's usual resolution for REGIONAL")
    au.add_argument("--body-limit", type=int,
                    help="body inspection limit in bytes (default: 16384 for a CloudFront web ACL, 8192 otherwise, "
                         "which is an ALB's default); up to 65536 if you raised it")
    pr = sub.add_parser("probe", help="list (or with --send, send) attack-like requests to your endpoint")
    pr.add_argument("url", help="your endpoint, e.g. https://dxxxx.cloudfront.net or the ALB DNS name")
    pr.add_argument("--send", action="store_true", help="actually send the requests (default: dry run)")
    group = pr.add_mutually_exclusive_group()
    group.add_argument("--only", help="comma-separated probe names")
    group.add_argument("--skip", help="comma-separated probe names, e.g. admin_path,log4j_query")
    pr.add_argument("--pad-kb", type=int, default=20, help="padding before the XSS in xss_padded (default 20)")
    return ap


def main(argv: list[str] | None = None, wafv2: Any = None, send: Callable | None = None) -> int:
    ap = _parser()
    args = ap.parse_args(argv)
    if args.cmd == "rule":
        print(json.dumps(match_rule(args.name, args.kind, args.priority, oversize=args.oversize), indent=2))
        return 0
    if args.cmd == "probe":
        try:
            return _cmd_probe(args, send or _send)
        except ValueError as exc:  # bad URL, unknown probe name, pad size
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if not args.json and not (args.name and args.id):
        ap.error("give --json, or --name and --id")
    if args.body_limit is not None and not 0 < args.body_limit <= 65536:
        ap.error("--body-limit must be 1..65536 bytes")
    try:
        if args.json:
            with open(args.json, encoding="utf-8-sig") as f:
                acl = json.load(f)
        else:
            if wafv2 is None:
                import boto3

                region = args.region or ("us-east-1" if args.scope == "CLOUDFRONT" else None)
                wafv2 = boto3.client("wafv2", region_name=region)
            acl = wafv2.get_web_acl(Name=args.name, Id=args.id, Scope=args.scope)
        findings = audit_web_acl(acl, body_limit=args.body_limit)
    except Exception as exc:  # unreadable file, bad JSON shape, boto3/botocore/credential errors
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(m + (" [warn]" if s == WARN else "") for s, m in findings) or "OK")
    return 1 if any(s == ERROR for s, _ in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
