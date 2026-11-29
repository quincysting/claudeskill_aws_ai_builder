"""Tests for waf_acl.py: fakes, the CLI as a subprocess on fixture files, and `audit --name/--id` against moto.
No AWS and no outside network: probes go to a fake send function or a local HTTP server on 127.0.0.1.
Run: python -m pytest -q test_waf_acl.py"""

import contextlib
import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
import urllib.error
import urllib.parse

import pytest

import waf_acl as w

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "waf_acl.py"
FIX = HERE / "fixtures" / "waf_acl"

TT = [{"Priority": 0, "Type": "URL_DECODE"}]
CRS = {"Name": "crs", "OverrideAction": {"None": {}},
       "Statement": {"ManagedRuleGroupStatement": {"VendorName": "AWS", "Name": "AWSManagedRulesCommonRuleSet"}}}
IP_BLOCK = {"Name": "ipBlocklist", "Priority": 0, "Action": {"Block": {}},
            "Statement": {"IPSetReferenceStatement": {"ARN": "arn:aws:wafv2:us-east-1:111122223333:global/ipset/x"}}}


def errors(out):
    return [m for s, m in out if s == w.ERROR]


def xss(ftm, **extra):
    return {"XssMatchStatement": {"FieldToMatch": ftm, "TextTransformations": TT, **extra}}


def rule(name, stmt, action="Block"):
    return {"Name": name, "Action": {action: {}}, "Statement": stmt}


def copy(x):
    return json.loads(json.dumps(x))


# A custom SQLi rule with CONTINUE next to the Core rule set, then the Core rule set replaced by a custom XSS rule
# with CONTINUE. In testing, a padded XSS got 403 from the first and 200 from the second.
WITH_CRS = {"Name": "acl", "DefaultAction": {"Allow": {}}, "ARN": "arn:aws:wafv2:us-east-1:111122223333:global/webacl/acl/a1",
            "Rules": [IP_BLOCK, w.match_rule("matchSQLi", "sqli", 1, oversize="CONTINUE"), CRS]}
CRS_REPLACED = {"Name": "acl", "DefaultAction": {"Allow": {}}, "ARN": "arn:aws:wafv2:us-east-1:111122223333:global/webacl/acl/a1",
                "Rules": [IP_BLOCK, w.match_rule("matchSQLi", "sqli", 1, oversize="CONTINUE"),
                          w.match_rule("matchXSS", "xss", 2, oversize="CONTINUE")]}


def test_match_rule_shape():
    r = w.match_rule("matchXSS", "xss", 2)
    stmts = r["Statement"]["OrStatement"]["Statements"]
    assert [s["XssMatchStatement"]["FieldToMatch"] for s in stmts] == [
        {"QueryString": {}}, {"Body": {"OversizeHandling": "MATCH"}}, {"SingleHeader": {"Name": "cookie"}}]
    assert r["Action"] == {"Block": {}} and r["VisibilityConfig"]["MetricName"] == "matchXSS"
    for kind, bad in (("rce", {}), ("xss", {"oversize": "maybe"}), ("xss", {"action": "Allow"})):
        with pytest.raises(ValueError):
            w.match_rule("x", kind, 1, **bad)


def test_built_rules_audit_clean():
    acl = {"Name": "a", "DefaultAction": {"Allow": {}},
           "Rules": [w.match_rule("matchSQLi", "sqli", 1), w.match_rule("matchXSS", "xss", 2)]}
    assert w.audit_web_acl(acl) == [] and w.audit_web_acl({"WebACL": acl}) == []


def test_audit_matches_the_padded_probe_results():
    with_crs = w.audit_web_acl(WITH_CRS)
    assert [s for s, _ in with_crs] == [w.WARN] and "body size rule blocks" in with_crs[0][1]
    replaced = errors(w.audit_web_acl(CRS_REPLACED))
    assert {m.split(":")[0] for m in replaced} == {"matchSQLi", "matchXSS"}
    assert all("payload placed after the inspection limit passes" in m for m in replaced)


def test_gaps_counts_and_overrides():
    assert errors(w.audit_web_acl({"Name": "empty", "DefaultAction": {"Allow": {}}}))[0].startswith(
        "web ACL empty has no rules")
    weak = rule("x", {"XssMatchStatement": {"FieldToMatch": {"QueryString": {}},
                                            "TextTransformations": [{"Priority": 0, "Type": "NONE"}]}}, "Count")
    out = w.audit_web_acl({"Rules": [weak]})
    assert (w.WARN, "x: action is Count, not Block") in out
    assert (w.ERROR, "no blocking XSS inspection of query, body, cookie") in out
    assert any("whole managed group is in Count" in m for _, m in w.audit_web_acl(
        {"Rules": [dict(CRS, OverrideAction={"Count": {}})]}))
    counted = copy(CRS)
    counted["Statement"]["ManagedRuleGroupStatement"]["RuleActionOverrides"] = [
        {"Name": "CrossSiteScripting_BODY", "ActionToUse": {"Count": {}}}]
    out = w.audit_web_acl({"Rules": [counted, w.match_rule("s", "sqli", 1)]})
    assert (w.WARN, "crs: rules overridden to a non-blocking action: CrossSiteScripting_BODY") in out
    assert (w.ERROR, "no blocking XSS inspection of body") in out


def test_conditional_partial_and_scoped_statements_are_not_coverage():
    full = w.match_rule("s", "sqli", 1)  # SQLi fully covered, so only XSS findings matter below
    uri = {"ByteMatchStatement": {"FieldToMatch": {"UriPath": {}}, "PositionalConstraint": "STARTS_WITH",
                                  "SearchString": "/app", "TextTransformations": TT}}
    gated = rule("gated", {"AndStatement": {"Statements": [uri, w.match_rule("x", "xss", 2)["Statement"]]}})
    out = w.audit_web_acl({"Rules": [full, gated]})
    assert (w.ERROR, "no blocking XSS inspection of query, body, cookie") in out
    assert any("only applies when other AND conditions match" in m for _, m in out)
    partial = rule("p", {"OrStatement": {"Statements": [
        xss({"SingleQueryArgument": {"Name": "q"}}),
        xss({"JsonBody": {"MatchScope": "ALL", "OversizeHandling": "MATCH", "MatchPattern": {"All": {}}}}),
        xss({"Cookies": {"MatchPattern": {"IncludedCookies": ["sid"]}, "MatchScope": "ALL",
                         "OversizeHandling": "MATCH"}})]}})
    out = w.audit_web_acl({"Rules": [full, partial]})
    assert (w.ERROR, "no blocking XSS inspection of query, body, cookie") in out
    assert sum("not counted as full coverage" in m for _, m in out) == 3
    all_cookies = rule("c", xss({"Cookies": {"MatchPattern": {"All": {}}, "MatchScope": "ALL",
                                             "OversizeHandling": "MATCH"}}))
    assert "cookie" not in errors(w.audit_web_acl({"Rules": [full, all_cookies]}))[0]
    scoped = copy(CRS)
    scoped["Statement"]["ManagedRuleGroupStatement"]["ScopeDownStatement"] = uri
    assert (w.ERROR, "no blocking XSS inspection of query, body, cookie") in w.audit_web_acl({"Rules": [full, scoped]})
    allowed = copy(CRS)
    allowed["Statement"]["ManagedRuleGroupStatement"]["RuleActionOverrides"] = [
        {"Name": "CrossSiteScripting_BODY", "ActionToUse": {"Allow": {}}},
        {"Name": "SizeRestrictions_BODY", "ActionToUse": {"Captcha": {}}}]
    assert (w.ERROR, "no blocking XSS inspection of body") in w.audit_web_acl({"Rules": [full, allowed]})
    excl = copy(CRS)
    excl["Statement"]["ManagedRuleGroupStatement"]["ExcludedRules"] = [{"Name": "CrossSiteScripting_COOKIE"}]
    assert (w.ERROR, "no blocking XSS inspection of cookie") in w.audit_web_acl({"Rules": [excl, full]})
    assert not any("not counted as full coverage" in m for _, m in w.audit_web_acl(
        {"Rules": [rule("uri", xss({"UriPath": {}})), full]}))


def test_size_guards_and_oversize_handling():
    full = w.match_rule("s", "sqli", 1)
    cont_xss = w.match_rule("matchXSS", "xss", 2, oversize="CONTINUE")
    big = rule("big", {"SizeConstraintStatement": {"FieldToMatch": {"Body": {}}, "ComparisonOperator": "GT",
                                                   "Size": 10_000_000, "TextTransformations": TT}})
    assert errors(w.audit_web_acl({"Rules": [full, cont_xss, big]}))          # over the limit: never fires
    ok = rule("ok", {"SizeConstraintStatement": {"FieldToMatch": {"Body": {}}, "ComparisonOperator": "GT",
                                                  "Size": 8192, "TextTransformations": TT}})
    out = w.audit_web_acl({"Rules": [full, cont_xss, ok]}, body_limit=16384)
    assert errors(out) == [] and not any(m.startswith("ok:") for _, m in out)
    assert errors(w.audit_web_acl({"Rules": [full, cont_xss, ok]}, body_limit=8192))  # at an ALB default limit
    uri = {"ByteMatchStatement": {"FieldToMatch": {"UriPath": {}}, "PositionalConstraint": "STARTS_WITH",
                                  "SearchString": "/app", "TextTransformations": TT}}
    gated_guard = rule("gg", {"AndStatement": {"Statements": [ok["Statement"], uri]}})
    assert errors(w.audit_web_acl({"Rules": [full, cont_xss, gated_guard]}))
    assert errors(w.audit_web_acl({"Rules": [full, w.match_rule("n", "xss", 2, oversize="NO_MATCH")]}))
    sqli_set = {"Name": "sq", "OverrideAction": {"None": {}}, "Statement": {"ManagedRuleGroupStatement": {
        "VendorName": "AWS", "Name": "AWSManagedRulesSQLiRuleSet"}}}
    out = w.audit_web_acl({"Rules": [sqli_set, w.match_rule("x", "xss", 2)]})
    assert any(s == w.WARN and "managed body rules inspect only the first 8192 bytes" in m for s, m in out)


def test_rule_groups_labels_and_bad_input():
    rg = {"Name": "mine", "OverrideAction": {"None": {}}, "Statement": {"RuleGroupReferenceStatement": {"ARN": "a"}}}
    out = w.audit_web_acl({"Rules": [rg]})
    assert (w.WARN, "mine: custom rule group not audited") in out
    assert (w.ERROR, "no blocking XSS inspection of query, body, cookie (unless inside unaudited rule groups: "
                     "mine)") in out
    geo = rule("geo", {"LabelMatchStatement": {"Scope": "LABEL", "Key": "awswaf:clientip:geo:country:XX"}})
    assert len(errors(w.audit_web_acl({"Rules": [geo]}))) == 2
    lbl = rule("lbl", {"LabelMatchStatement": {"Scope": "LABEL",
                                               "Key": "awswaf:managed:aws:core-rule-set:CrossSiteScripting_Body"}})
    # nothing adds that label, so the label rule can never match: missing XSS coverage stays an error
    assert len(errors(w.audit_web_acl({"Rules": [lbl]}))) == 2
    noname = copy(CRS)
    noname["Statement"]["ManagedRuleGroupStatement"]["RuleActionOverrides"] = [{"ActionToUse": {"Count": {}}}]
    assert any("non-blocking action: ?" in m for _, m in w.audit_web_acl({"Rules": [noname]}))
    for bad in ({}, {"WebACLs": [{"Name": "acl"}]}, [1], {"WebACL": None}, {"Name": "a", "Rules": "x"}):
        with pytest.raises(ValueError):
            w.audit_web_acl(bad)


def fake_send(seen):
    def send(url, method, headers, body):
        seen.append((url, method, len(body or "")))
        if len(body or "") > 16384:
            return 200                          # the padded payload slips past a CONTINUE body rule
        text = urllib.parse.unquote(url + str(headers) + (body or ""))
        return 403 if any(s in text for s in ("<script", "' OR", "UNION", "${jndi", "/admin")) else 200
    return send


def test_probe_results_and_url_handling():
    seen = []
    res = w.probe("https://d123.cloudfront.net/ignored?x=1", send=fake_send(seen))
    status = {c.name: (s, ok) for c, s, ok in res}
    assert status["canary_get"] == (200, True) and status["sqli_cookie"] == (403, True)
    assert status["sqli_keywords"] == (200, True)                 # info only
    assert status["xss_padded"] == (200, False)
    assert seen[0][0] == "https://d123.cloudfront.net/" and max(n for *_, n in seen) > 20 * 1024
    assert w.probe("h", w.select(only="xss_padded"), pad_kb=70, send=fake_send(seen))[0][1] == 200
    assert seen[-1][2] > 70 * 1024
    assert not w.probe("h", w.select(only="canary_get"), send=lambda *a: "error: URLError")[0][2]
    assert [c.name for c in w.select(skip="admin_path,log4j_query")][-1] == "xss_padded"
    for bad, kw in (("ftp://x", {}), ("https://user:pw@h/", {}), ("http://", {}), ("h", {"pad_kb": 0})):
        with pytest.raises(ValueError) as e:
            w.probe(bad, send=fake_send([]), **kw)
        assert "pw" not in str(e.value)
    with pytest.raises(ValueError):
        w.select(only="nope")


def test_probe_is_a_dry_run_without_send(capsys):
    called = []
    assert w.main(["probe", "https://d123.cloudfront.net"], send=lambda *a: called.append(a)) == 0
    assert called == [] and "dry run: nothing sent" in capsys.readouterr().out


def test_probe_cli_exit_codes():
    send = fake_send([])
    assert w.main(["probe", "h", "--send"], send=send) == 1                       # padded XSS passed
    assert w.main(["probe", "h", "--send", "--skip", "xss_padded"], send=send) == 0
    assert w.main(["probe", "h", "--send"], send=lambda *a: "error: URLError") == 2   # nothing answered
    for argv in (["probe", "ftp://x"], ["probe", "h", "--send", "--pad-kb", "0"], ["probe", "h", "--only", "nope"]):
        assert w.main(argv, send=send) == 2, argv


class FakeOrigin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/moved"):
            self.send_response(302)
            self.send_header("Location", "/")
        else:
            self.send_response(403 if "%3Cscript" in self.path else 200)
        self.end_headers()

    def log_message(self, *args):  # keep test output quiet
        pass


@contextlib.contextmanager
def local_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOrigin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_send_reports_redirects_statuses_and_unreachable():
    with local_server() as base:
        assert w._send(base + "/moved", "GET", {}, None) == 302          # reported, not followed
        assert w._send(base + "/?q=" + w.XSS, "GET", {}, None) == 403
        assert w._send(base + "/", "GET", {}, None) == 200
    assert str(w._send(base + "/", "GET", {}, None)).startswith("error:")  # server is gone
    assert any(isinstance(h, w._NoRedirect) for h in w._OPENER.handlers)


def test_send_maps_protocol_errors(monkeypatch):
    class Fake:
        def __init__(self, exc):
            self.exc = exc

        def open(self, req, timeout):
            raise self.exc
    monkeypatch.setattr(w, "_OPENER", Fake(urllib.error.HTTPError("http://h/", 301, "Moved", None, None)))
    assert w._send("http://h/", "POST", {}, "a=1") == 301
    monkeypatch.setattr(w, "_OPENER", Fake(http.client.BadStatusLine("junk")))
    assert w._send("http://h/", "GET", {}, None) == "error: BadStatusLine"


class FakeWafv2:
    def __init__(self, acl=None, error=None):
        self.acl, self.error, self.calls = acl, error, []

    def get_web_acl(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return {"WebACL": self.acl, "LockToken": "t"}


def test_cli_rule_audit_and_errors(tmp_path, capsys):
    assert w.main(["rule", "--kind", "sqli", "--name", "s", "--priority", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["Name"] == "s"
    replaced, with_crs = tmp_path / "replaced.json", tmp_path / "with_crs.json"
    replaced.write_text(json.dumps({"WebACL": CRS_REPLACED}), encoding="utf-8-sig")   # BOM, like PowerShell output
    with_crs.write_text(json.dumps(WITH_CRS), encoding="utf-8")
    assert w.main(["audit", "--json", str(replaced)]) == 1
    assert w.main(["audit", "--json", str(with_crs)]) == 0
    bad = tmp_path / "bad.json"
    for text in ("{not json", "[1,2]", "{}", '{"WebACLs": []}', '{"Rules": "x"}'):
        bad.write_text(text, encoding="utf-8")
        assert w.main(["audit", "--json", str(bad)]) == 2, text
    assert w.main(["audit", "--json", str(tmp_path / "missing.json")]) == 2
    api = FakeWafv2(CRS_REPLACED)
    assert w.main(["audit", "--name", "acl", "--id", "1", "--scope", "REGIONAL"], wafv2=api) == 1
    assert api.calls == [{"Name": "acl", "Id": "1", "Scope": "REGIONAL"}]
    assert w.main(["audit", "--name", "acl", "--id", "1"], wafv2=FakeWafv2(error=RuntimeError("denied"))) == 2
    for argv in (["audit"], ["audit", "--json", str(replaced), "--body-limit", "70000"]):
        with pytest.raises(SystemExit) as e:
            w.main(argv)
        assert e.value.code == 2


# ---------------------------------------------------------------- fail-open regressions

def crs_counting_xss(priority):
    g = copy(CRS)
    g["Priority"] = priority
    g["Statement"]["ManagedRuleGroupStatement"]["RuleActionOverrides"] = [
        {"Name": n, "ActionToUse": {"Count": {}}}
        for n in ("CrossSiteScripting_QUERYARGUMENTS", "CrossSiteScripting_BODY", "CrossSiteScripting_COOKIE")]
    return g


def xss_labels(*suffixes, priority=5):
    keys = [{"LabelMatchStatement": {"Scope": "LABEL", "Key": f"awswaf:managed:aws:core-rule-set:{s}"}}
            for s in suffixes]
    stmt = keys[0] if len(keys) == 1 else {"OrStatement": {"Statements": keys}}
    return dict(rule("blockXssLabels", stmt), Priority=priority)


ALL_XSS_LABELS = ("CrossSiteScripting_Body", "CrossSiteScripting_QueryArguments", "CrossSiteScripting_Cookie")


def test_a_label_rule_counts_only_after_the_group_that_adds_the_label():
    full = dict(w.match_rule("s", "sqli", 0))
    before = w.audit_web_acl({"Rules": [full, crs_counting_xss(1), xss_labels(*ALL_XSS_LABELS)]})
    assert errors(before) == [] and any("may be covered by: label" in m for _, m in before)
    lbl = xss_labels("CrossSiteScripting_Body")
    after = w.audit_web_acl({"Rules": [full, crs_counting_xss(9), lbl]})   # labels not visible yet at priority 5
    assert any(m.startswith("no blocking XSS inspection") for m in errors(after))
    sqli_label = dict(rule("l2", {"LabelMatchStatement": {
        "Scope": "LABEL", "Key": "awswaf:managed:aws:sql-database:SQLi_Body"}}), Priority=5)
    assert any(m.startswith("no blocking SQLI") for m in errors(w.audit_web_acl({"Rules": [sqli_label]})))


def test_a_label_covers_only_its_own_field_and_not_under_an_and():
    full = dict(w.match_rule("s", "sqli", 0))
    out = w.audit_web_acl({"Rules": [full, crs_counting_xss(1), xss_labels("CrossSiteScripting_Body")]})
    assert errors(out) == ["no blocking XSS inspection of query, cookie"]
    assert any(m.startswith("no blocking XSS inspection of body (may be covered") for _, m in out)
    uri = {"ByteMatchStatement": {"FieldToMatch": {"UriPath": {}}, "PositionalConstraint": "STARTS_WITH",
                                  "SearchString": "/app", "TextTransformations": TT}}
    gated = dict(rule("gated", {"AndStatement": {"Statements": [uri, xss_labels(*ALL_XSS_LABELS)["Statement"]]}}),
                 Priority=5)
    assert errors(w.audit_web_acl({"Rules": [full, crs_counting_xss(1), gated]})) == [
        "no blocking XSS inspection of query, body, cookie"]


def test_rules_are_audited_in_priority_order_not_list_order():
    shuffled = [xss_labels(*ALL_XSS_LABELS), dict(w.match_rule("s", "sqli", 0)), crs_counting_xss(1)]
    assert errors(w.audit_web_acl({"Rules": shuffled})) == []                  # CRS listed last, evaluated first


def test_an_allow_rule_before_the_inspection_rules_is_an_error():
    everything = {"ByteMatchStatement": {"FieldToMatch": {"UriPath": {}}, "PositionalConstraint": "STARTS_WITH",
                                         "SearchString": "/", "TextTransformations": TT}}
    allow = dict(rule("allowAll", everything, "Allow"), Priority=0)
    out = w.audit_web_acl({"Rules": [allow, w.match_rule("s", "sqli", 1), w.match_rule("x", "xss", 2)]})
    assert any(m.startswith("allowAll: Allow runs before 2 rule(s)") for m in errors(out))
    tail = dict(w.match_rule("extra", "xss", 3))                                 # adds nothing new
    out = w.audit_web_acl({"Rules": [w.match_rule("s", "sqli", 1), w.match_rule("x", "xss", 2),
                                     dict(allow, Priority=2), tail]})
    assert errors(out) == [] and any("Allow ends evaluation" in m for _, m in out)
    assert not any("allowAll" in m for _, m in w.audit_web_acl(
        {"Rules": [w.match_rule("s", "sqli", 1), w.match_rule("x", "xss", 2), dict(allow, Priority=9)]}))


def test_the_core_rule_set_is_no_size_guard_at_an_8_kb_limit():
    out = w.audit_web_acl(WITH_CRS, body_limit=8192)                      # an ALB at its default limit
    assert any("matchSQLi" in m and "payload placed after the inspection limit" in m for m in errors(out))
    assert any("not counted as a body size guard" in m for _, m in out)
    assert errors(w.audit_web_acl(WITH_CRS, body_limit=16384)) == []


def test_rules_that_are_not_objects_are_bad_input():
    with pytest.raises(ValueError):
        w.audit_web_acl({"Name": "a", "Rules": ["matchXSS"]})


def test_a_canary_that_gets_an_error_status_fails():
    for status in (500, 502, 404):
        res = w.probe("h", w.select(only="canary_get"), send=lambda *a, s=status: s)
        assert res[0][2] is False, status
    assert w.probe("h", w.select(only="canary_get"), send=lambda *a: 302)[0][2]


# ---------------------------------------------------------------- the CLI as a subprocess

BLOCKED_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
BLOCKED_ENV.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                   AWS_EC2_METADATA_DISABLED="true", PYTHONDONTWRITEBYTECODE="1")


def run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=BLOCKED_ENV, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.parametrize("fixture,code,text", [
    ("acl_clean.json", 0, "OK"),
    ("acl_with_crs.json", 0, "body size rule blocks padded requests"),
    ("acl_crs_replaced.json", 1, "payload placed after the inspection limit passes"),
    ("not_an_acl.json", 2, "not a web ACL"),
])
def test_e2e_audit_fixture(fixture, code, text):
    r = run_cli("audit", "--json", str(FIX / fixture))
    assert r.returncode == code, r.stdout + r.stderr
    assert text in r.stdout + r.stderr


def test_e2e_audit_at_an_alb_limit_fails_the_crs_fixture():
    r = run_cli("audit", "--json", str(FIX / "acl_with_crs.json"), "--body-limit", "8192")
    assert r.returncode == 1 and "not counted as a body size guard" in r.stdout


def test_e2e_rule_output_audits_clean(tmp_path):
    r = run_cli("rule", "--kind", "xss", "--name", "matchXSS", "--priority", "2")
    assert r.returncode == 0
    acl = tmp_path / "acl.json"
    acl.write_text(json.dumps({"Name": "a", "Rules": [json.loads(r.stdout), w.match_rule("s", "sqli", 1)]}))
    assert run_cli("audit", "--json", str(acl)).returncode == 0


def test_e2e_probe_dry_run_sends_nothing():
    r = run_cli("probe", "https://unreachable.invalid")
    assert r.returncode == 0 and "dry run: nothing sent" in r.stdout


class BlockingOrigin(http.server.BaseHTTPRequestHandler):
    """403 for the attack patterns, but a padded body gets through, like a CONTINUE body rule."""

    def _answer(self, body=""):
        text = urllib.parse.unquote(self.path + str(self.headers.get("Cookie", "")) + body)
        attack = any(t in text for t in ("<script", "' OR", "UNION", "${jndi", "/admin"))
        self.send_response(403 if attack and len(body) <= 16384 else 200)
        self.end_headers()

    def do_GET(self):  # noqa: N802
        self._answer()

    def do_POST(self):  # noqa: N802
        self._answer(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())

    def log_message(self, *args):
        pass


def test_e2e_probe_send_against_a_local_origin():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BlockingOrigin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        r = run_cli("probe", base, "--send")
        assert r.returncode == 1 and "FAIL  xss_padded" in r.stdout and "PASS  sqli_cookie" in r.stdout
        assert run_cli("probe", base, "--send", "--skip", "xss_padded").returncode == 0
    finally:
        server.shutdown()
        server.server_close()
    assert run_cli("probe", base, "--send", "--only", "canary_get").returncode == 2   # nothing answers now


# ---------------------------------------------------------------- moto

def test_moto_audit_reads_the_web_acl_through_the_api(monkeypatch, capsys):
    moto = pytest.importorskip("moto")
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        import boto3

        api = boto3.client("wafv2", region_name="us-east-1")
        vis = {"SampledRequestsEnabled": True, "CloudWatchMetricsEnabled": True, "MetricName": "acl"}
        ids = {}
        for name, fixture in (("clean", "acl_clean.json"), ("replaced", "acl_crs_replaced.json")):
            rules = json.loads((FIX / fixture).read_text())["WebACL"]["Rules"]
            ids[name] = api.create_web_acl(Name=name, Scope="REGIONAL", DefaultAction={"Allow": {}}, Rules=rules,
                                           VisibilityConfig=vis)["Summary"]["Id"]
        args = ["audit", "--scope", "REGIONAL", "--region", "us-east-1"]
        assert w.main(args + ["--name", "clean", "--id", ids["clean"]]) == 0      # boto3 client built by the script
        assert w.main(args + ["--name", "replaced", "--id", ids["replaced"]]) == 1
        assert "payload placed after the inspection limit passes" in capsys.readouterr().out
        assert w.main(args + ["--name", "missing", "--id", "0000"]) == 2



def test_the_default_body_limit_follows_the_web_acl_scope():
    regional = dict(WITH_CRS, ARN="arn:aws:wafv2:eu-west-1:111122223333:regional/webacl/acl/a1")
    assert any("not counted as a body size guard" in m for _, m in w.audit_web_acl(regional))   # 8 KB default
    assert errors(w.audit_web_acl(regional, body_limit=16384)) == []
    guard = rule("guard", {"SizeConstraintStatement": {"FieldToMatch": {"Body": {}}, "ComparisonOperator": "GT",
                                                       "Size": 12000, "TextTransformations": TT}})
    no_arn = {"Rules": [w.match_rule("s", "sqli", 1, oversize="CONTINUE"), w.match_rule("x", "xss", 2), guard]}
    assert errors(w.audit_web_acl(no_arn))                                  # GT 12000 never fires at 8 KB
    assert w.default_body_limit(WITH_CRS) == 16384 and w.default_body_limit({}) == 8192


def test_cookie_and_header_inspection_needs_oversize_match():
    full = w.match_rule("s", "sqli", 1)
    cookies = rule("c", {"OrStatement": {"Statements": [
        xss({"QueryString": {}}), xss({"Body": {"OversizeHandling": "MATCH"}}),
        xss({"Cookies": {"MatchPattern": {"All": {}}, "MatchScope": "ALL", "OversizeHandling": "CONTINUE"}})]}})
    assert any("inspects Cookies with OversizeHandling CONTINUE" in m for m in errors(w.audit_web_acl({"Rules": [full, cookies]})))
    headers = rule("h", xss({"Headers": {"MatchPattern": {"All": {}}, "MatchScope": "ALL", "OversizeHandling": "NO_MATCH"}}))
    assert any("inspects Headers with OversizeHandling NO_MATCH" in m for m in errors(w.audit_web_acl({"Rules": [full, headers]})))
    ok = copy(cookies)
    ok["Statement"]["OrStatement"]["Statements"][2]["XssMatchStatement"]["FieldToMatch"]["Cookies"]["OversizeHandling"] = "MATCH"
    assert errors(w.audit_web_acl({"Rules": [full, ok]})) == []
