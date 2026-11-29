"""Tests for lex_bot_audit.py on synthetic bot exports and Lambda code (no card data), including the CLI run
as a subprocess on fixtures/lex_bot_audit/. No AWS calls.
Run: python -m pytest -q scripts/test_lex_bot_audit.py"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import lex_bot_audit as a


def _w(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(obj if isinstance(obj, str) else json.dumps(obj))


def _bot(root, *, obfuscate=False, gate_balance=False, ttl_turns=5, faq_ctx="contextCardAuthforFAQ", locale="en_US"):
    loc = os.path.join(root, "Bot", "BotLocales", locale)
    _w(os.path.join(loc, "SlotTypes", "CardNumber", "SlotType.json"),
       {"name": "CardNumber", "valueSelectionSetting": {"regexFilter": {"pattern": "[0-9]{15,16}"}}})
    _w(os.path.join(loc, "SlotTypes", "SecCode", "SlotType.json"),
       {"name": "SecCode", "valueSelectionSetting": {"regexFilter": {"pattern": "^[0-9]{3}$"}}})
    obf = {"obfuscationSetting": {"obfuscationSettingType": "DefaultObfuscation" if obfuscate else "None"}}

    def intent(name, utter, slots, **kw):
        d = os.path.join(loc, "Intents", name)
        _w(os.path.join(d, "Intent.json"), {"name": name, "sampleUtterances": [{"utterance": u} for u in utter], **kw})
        for s in slots:
            _w(os.path.join(d, "Slots", s["name"], "Slot.json"), s)

    intent("CardAuth", ["verify my card"], [{"name": "Number", "slotTypeName": "CardNumber", **obf}],
           outputContexts=[{"name": "contextCardAuth", "turnsToLive": 20, "timeToLiveInSeconds": 300},
                           {"name": "contextCardAuthforFAQ", "turnsToLive": ttl_turns, "timeToLiveInSeconds": 90}],
           fulfillmentCodeHook={"enabled": True})
    intent("CardServicesFAQ", ["tell me about my card"],
           [{"name": "CardNumber", "slotTypeName": "CardNumber", **obf,
             "valueElicitationSetting": {"defaultValueSpecification": {"defaultValueList": [
                 {"defaultValue": f"#{faq_ctx}.CardNumber"}]}}}],
           inputContexts=[{"name": "contextCardAuthforFAQ"}], fulfillmentCodeHook={"enabled": True})
    # 'Code' is not a sensitive name: detected through its anchored 3-digit regex type + the 'Code' hint
    intent("CheckBalance", ["check my balance"],
           [{"name": "CardNumber", "slotTypeName": "CardNumber", **obf}, {"name": "Code", "slotTypeName": "SecCode", **obf}],
           inputContexts=[{"name": "contextCardAuth"}] if gate_balance else [], fulfillmentCodeHook={"enabled": True})
    intent("Empty", [], [])
    intent("FallbackIntent", [], [], parentIntentSignature="AMAZON.FallbackIntent")
    return root


def _set(findings):
    return {(f.severity, f.where) for f in findings}


def test_name_and_regex_kinds():
    expect = {"CardNumber": "PAN", "CardNo": "PAN", "PanNumber": "PAN", "CVV": "CVV", "cvv2": "CVV",
              "SecurityCode": "CVV", "pinCode": "PIN", "CustomerPin": "PIN", "SetCardPIN": "PIN", "SSN": "SSN",
              "AccountNumber": "ACCOUNT", "IBAN": "ACCOUNT", "SSNLast4Digits": "PARTIAL",
              "AccountNumberLast4digits": "PARTIAL", "Zipcode": None, "PaymentOption": None, "spinner": None,
              "opinion": None, "decide": None, "Accident": None, "Span": None, "Japan": None,
              "BusinessName": None, "ClassName": None, "SocialMediaHandle": None, "creditCardType": None,
              "RoutingPreference": None}
    got = {n: a.name_kind(n) for n in expect}
    assert got == expect, {n: (got[n], expect[n]) for n in expect if got[n] != expect[n]}
    assert a.regex_kind("^[0-9]{16}$") == "PAN" and a.regex_kind("\\d{13,19}") == "PAN"
    assert a.regex_kind("[0-9]{4}", "Last4") == "SHORTCODE"           # 4 digits, no code hint -> WARN only
    assert a.regex_kind("[0-9]{3,4}$", "VerificationCode") == "CVV"
    assert a.regex_kind("[0-9]{5}") is None                           # ZIP


def test_risky_bot_exact_findings():
    with tempfile.TemporaryDirectory() as d:
        f = a.audit_bot(a.load_export(_bot(d)))
        assert _set(f) == {
            ("HIGH", "en_US/CardAuth.Number"), ("HIGH", "en_US/CardServicesFAQ.CardNumber"),
            ("HIGH", "en_US/CheckBalance.CardNumber"), ("HIGH", "en_US/CheckBalance.Code"),
            ("HIGH", "en_US/CheckBalance"), ("ERROR", "en_US/Empty"),
            ("WARN", "en_US/CardAuth->contextCardAuthforFAQ")}, _set(f)
        code = [x.message for x in f if x.where == "en_US/CheckBalance.Code"]
        assert len(code) == 2 and any("PCI" in m for m in code)          # unobfuscated + CVV-in-chat


def test_fixed_bot_keeps_only_policy_findings():
    with tempfile.TemporaryDirectory() as d:
        f = [x for x in a.audit_bot(a.load_export(_bot(d, obfuscate=True, gate_balance=True, ttl_turns=20)))
             if not x.where.endswith("/Empty")]
        assert [(x.severity, x.where) for x in f] == [("HIGH", "en_US/CheckBalance.Code"),
                                                     ("WARN", "en_US/CardAuth->contextCardAuthforFAQ")]  # 90 s


def test_default_value_unknown_context_is_warn():
    with tempfile.TemporaryDirectory() as d:
        f = a.audit_bot(a.load_export(_bot(d, faq_ctx="contextCardAuthFAQ")))
        assert any(x.severity == "WARN" and "contextCardAuthFAQ" in x.message for x in f)


def test_locales_are_audited_separately():
    with tempfile.TemporaryDirectory() as d:
        _bot(d, obfuscate=True, gate_balance=True, ttl_turns=20, locale="en_US")
        _bot(d, obfuscate=False, locale="es_ES")
        f = a.audit_bot(a.load_export(d))
        assert ("HIGH", "es_ES/CheckBalance") in _set(f) and ("HIGH", "en_US/CheckBalance") not in _set(f)
        assert ("HIGH", "es_ES/CheckBalance.CardNumber") in _set(f)


def test_malformed_shapes_do_not_crash():
    with tempfile.TemporaryDirectory() as d:
        loc = os.path.join(d, "Bot", "BotLocales", "en_US", "Intents", "X")
        _w(os.path.join(loc, "Intent.json"), {"name": None, "sampleUtterances": "nope", "outputContexts": ["ctx"],
                                              "inputContexts": [1], "fulfillmentCodeHook": {"enabled": True}})
        _w(os.path.join(loc, "Slots", "S", "Slot.json"), {"name": None, "valueElicitationSetting": {
            "defaultValueSpecification": {"defaultValueList": ["#a.b"]}}})
        _w(os.path.join(d, "Bot", "BotLocales", "en_US", "Intents", "Y", "Intent.json"),
           {"name": "Y", "sampleUtterances": [{"utterance": "y"}], "outputContexts": [
               {"name": "c", "turnsToLive": "5s", "timeToLiveInSeconds": None}]})
        assert a.main([d]) == 1                                           # X: no utterances -> ERROR, no traceback


def test_lambda_ast_checks():
    src = (
        "from boto3.dynamodb.conditions import Attr as A, Key\n"          # 1
        "def h(intent_request, table, logger):\n"                         # 2
        "    print(intent_request)\n"                                     # 3 HIGH event
        "    print('id', intent_request['sessionId'])\n"                  # 4 safe field
        "    logger.debug('req {}'.format(intent_request))\n"             # 5 HIGH event
        "    s = intent_request['sessionState']\n"                        # 6
        "    print(s)\n"                                                  # 7 HIGH alias
        "    rows = table.query(KeyConditionExpression=Key('k').eq(1))\n" # 8
        "    print('rows', rows)\n"                                       # 9 HIGH rows
        "    ok = table.query(FilterExpression=A('a').eq(1) & A('b').eq(2))\n"  # 10 fine
        "    bad = table.scan(FilterExpression=A('a').eq(1) and A('b').eq(2))\n"  # 11 ERROR + WARN
        "    try:\n        pass\n    except:\n        pass\n"             # 14 WARN
        "    try:\n        pass\n    except:\n        raise\n"            # 18 re-raise: fine
        "    if ok and bad:\n        print('done')\n"                     # 20/21 fine
    )
    with tempfile.TemporaryDirectory() as d:
        lam = os.path.join(d, "fn")
        _w(os.path.join(lam, "h.py"), src)
        _w(os.path.join(lam, "node_modules", "x", "bad.py"), "def broken(:\n")       # skipped dir
        with open(os.path.join(lam, "latin.py"), "wb") as fh:                         # PEP 263 cookie
            fh.write(b"# -*- coding: latin-1 -*-\nx = '\xe9'\nprint(event)\n")
        got = {(f.severity, f.where) for f in a.audit_lambda_dir(lam)}
        assert got == {("HIGH", "fn/h.py:3"), ("HIGH", "fn/h.py:5"), ("HIGH", "fn/h.py:7"), ("HIGH", "fn/h.py:9"),
                       ("ERROR", "fn/h.py:11"), ("WARN", "fn/h.py:11"), ("WARN", "fn/h.py:14"),
                       ("HIGH", "fn/latin.py:3")}, got


def test_lambda_false_positive_guards():
    src = (
        "import os\n"                                                               # 1
        "def h(event, table, p, q, ok):\n"                                           # 2
        "    if p.exists() and q.exists():\n        pass\n"                        # 3 pathlib, not boto3
        "    if ok and os.path.exists('x'):\n        pass\n"                       # 5
        "    name = event['sessionState']['intent']['name']\n"                     # 7 harmless leaf
        "    print(name)\n"                                                          # 8
        "    print(event['currentIntent']['name'])\n"                                # 9
        "    print(event['sessionState']['intent']['slots']['CardNumber'])\n"       # 10 HIGH slot value
        "    r = table.get_item(Key={'id': 1})\n"                                    # 11
        "    print(r['ResponseMetadata']['HTTPStatusCode'], len(r))\n"              # 12 metadata only
        "    item = r['Item']\n"                                                     # 13
        "    print(f'{item}')\n"                                                     # 14 HIGH row alias
    )
    with tempfile.TemporaryDirectory() as d:
        _w(os.path.join(d, "fn", "h.py"), src)
        got = {(f.severity, f.where) for f in a.audit_lambda_dir(os.path.join(d, "fn"))}
        assert got == {("HIGH", "fn/h.py:10"), ("HIGH", "fn/h.py:14")}, got


def test_botlocales_dir_as_root_keeps_locales_apart():
    with tempfile.TemporaryDirectory() as d:
        _bot(d, obfuscate=True, gate_balance=True, ttl_turns=20, locale="en_US")
        _bot(d, obfuscate=False, locale="es_ES")
        f = a.audit_bot(a.load_export(os.path.join(d, "Bot", "BotLocales")))
        assert ("HIGH", "es_ES/CheckBalance") in _set(f) and ("HIGH", "en_US/CheckBalance") not in _set(f)


def _intent(loc, name, slots=(), **kw):
    d = os.path.join(loc, "Intents", name)
    _w(os.path.join(d, "Intent.json"), {"name": name, "sampleUtterances": [{"utterance": name.lower()}], **kw})
    for s in slots:
        _w(os.path.join(d, "Slots", s["name"], "Slot.json"), s)


def test_consumed_context_alone_does_not_exempt_the_producer():
    card = {"name": "CardNumber", "slotTypeName": "AMAZON.AlphaNumeric",
            "obfuscationSetting": {"obfuscationSettingType": "DefaultObfuscation"}}
    produce = {"fulfillmentCodeHook": {"enabled": True},
               "outputContexts": [{"name": "paid", "turnsToLive": 20, "timeToLiveInSeconds": 600}]}
    with tempfile.TemporaryDirectory() as d:
        loc = os.path.join(d, "Bot", "BotLocales", "en_US")
        _intent(loc, "MakePayment", [card], **produce)
        _intent(loc, "ShowReceipt", inputContexts=[{"name": "paid"}])
        assert ("HIGH", "en_US/MakePayment") in _set(a.audit_bot(a.load_export(d)))
        assert a.main([d]) == 1
    with tempfile.TemporaryDirectory() as d:                           # the same shape, named as the auth step
        loc = os.path.join(d, "Bot", "BotLocales", "en_US")
        _intent(loc, "VerifyCard", [card], **produce)
        _intent(loc, "ShowReceipt", inputContexts=[{"name": "paid"}])
        assert a.audit_bot(a.load_export(d)) == []


def test_event_parameter_is_found_by_position():
    src = (
        "def lambda_handler(evt, context):\n"                             # 1
        "    print(evt)\n"                                                # 2 HIGH: first param before context
        "class Bot:\n"                                                    # 3
        "    def handle(self, req, ctx):\n"                               # 4
        "        logger.info('in %s', req['sessionState'])\n"            # 5 HIGH
        "def helper(items, other):\n"                                     # 6 not a handler signature
        "    print(items)\n"                                              # 7 (names are tracked per file)
    )
    with tempfile.TemporaryDirectory() as d:
        _w(os.path.join(d, "fn", "h.py"), src)
        got = {(f.severity, f.where) for f in a.audit_lambda_dir(os.path.join(d, "fn"))}
    assert got == {("HIGH", "fn/h.py:2"), ("HIGH", "fn/h.py:5")}, got


def test_unparsable_lambda_file_is_bad_input():
    with tempfile.TemporaryDirectory() as d:
        bot = _bot(os.path.join(d, "bot"), obfuscate=True, gate_balance=True, ttl_turns=20)
        _w(os.path.join(d, "fn", "ok.py"), "x = 1\n")
        _w(os.path.join(d, "fn", "py2.py"), "print 'hello'\n")
        try:
            a.audit_lambda_dir(os.path.join(d, "fn"))
            raise AssertionError("an unparsable file must not be skipped")
        except ValueError as exc:
            assert "fn/py2.py" in str(exc)
        assert a.main([bot, "--lambda-dir", os.path.join(d, "fn")]) == 2


def test_cli_exit_codes_and_json():
    with tempfile.TemporaryDirectory() as d:
        bot = _bot(os.path.join(d, "bot"))
        assert a.main([bot]) == 1
        assert a.main([bot, "--json"]) == 1
        assert a.main([os.path.join(d, "missing")]) == 2
        os.makedirs(os.path.join(d, "empty"))
        assert a.main([os.path.join(d, "empty")]) == 2                     # no Intent.json
        _w(os.path.join(d, "badjson", "Intents", "X", "Intent.json"), "[1]")
        assert a.main([os.path.join(d, "badjson")]) == 2
        _w(os.path.join(d, "clean", "Intents", "Hello", "Intent.json"),
           {"name": "Hello", "sampleUtterances": [{"utterance": "hi"}]})
        assert a.main([os.path.join(d, "clean")]) == 0


# ---------------------------------------------------------------- end to end: the CLI as a subprocess

SCRIPT = Path(__file__).resolve().with_name("lex_bot_audit.py")
FIX = SCRIPT.parent / "fixtures" / "lex_bot_audit"


def _cli(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def test_cli_end_to_end_clean_risky_and_malformed_exports():
    ok = _cli(FIX / "clean_export")
    assert (ok.returncode, ok.stdout.strip()) == (0, "locales=1 intents=3 findings=0"), ok.stdout + ok.stderr
    bad = _cli(FIX / "risky_export", "--lambda-dir", FIX / "risky_lambda")
    assert bad.returncode == 1, bad.stderr
    for line in ("HIGH  en_US/CheckBalance: fulfils with CVV/PAN slots but has no input context",
                 "HIGH  en_US/CheckBalance.SecurityCode: CVV collected in chat",
                 "HIGH  en_US/CheckBalance.CardNumber: PAN slot without DefaultObfuscation",
                 "HIGH  risky_lambda/fulfillment.py:6: logs the Lex event",
                 "HIGH  risky_lambda/fulfillment.py:8: logs DynamoDB results",
                 "ERROR risky_lambda/fulfillment.py:7: boto3 conditions joined with `and`"):
        assert line in bad.stdout, (line, bad.stdout)
    js = _cli(FIX / "risky_export", "--json")
    assert js.returncode == 1 and {"severity", "where", "message"} <= set(json.loads(js.stdout)[0])
    broken = _cli(FIX / "malformed_export")
    assert (broken.returncode, broken.stdout) == (2, "") and "expected a JSON object" in broken.stderr
    assert _cli(FIX / "no_such_export").returncode == 2


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
