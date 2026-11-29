"""Self-test for presignup_allowlist.py. No AWS needed.

Run: python -m pytest -q test_presignup_allowlist.py
"""
import pytest

from presignup_allowlist import SignUpDenied, decide, domain_allowed, lambda_handler, main


def event(source="PreSignUp_SignUp", email="ann@bank.example", **attrs):
    return {"triggerSource": source, "request": {"userAttributes": {"email": email, **attrs}}, "response": {}}


ENV = {"ALLOWED_EMAIL_DOMAINS": "bank.example, .partner.example"}


def test_allowlisted_signup_needs_code_by_default():
    out = decide(event(), ENV)["response"]
    assert out == {"autoConfirmUser": False, "autoVerifyEmail": False, "autoVerifyPhone": False}
    out = decide(event(), {**ENV, "AUTO_CONFIRM": "true"})["response"]
    assert out["autoConfirmUser"] is True and out["autoVerifyEmail"] is False   # never auto-verify on self sign-up


@pytest.mark.parametrize("email", ["eve@evil.example", "eve@bank.example.evil.example", "not-an-email", "",
                                   "x@sub.bank.example"])
def test_other_domains_denied(email):
    with pytest.raises(SignUpDenied):
        decide(event(email=email), ENV)


def test_subdomain_rule_phone_and_federation():
    assert domain_allowed("a@eu.partner.example", [".partner.example"])   # leading '.' = domain + subdomains
    assert domain_allowed("a@partner.example", [".partner.example"])
    assert not domain_allowed("a@eu.partner.example", ["partner.example"])  # exact match only
    assert not domain_allowed("a@notpartner.example", [".partner.example"])
    out = decide(event(phone_number="+15550100"), ENV)["response"]
    assert out["autoVerifyPhone"] is False
    with pytest.raises(SignUpDenied, match="Federated"):  # an unvouched IdP email can't pass the allow-list
        decide(event("PreSignUp_ExternalProvider"), ENV)
    fed = decide(event("PreSignUp_ExternalProvider"), {**ENV, "TRUST_IDP_EMAIL": "yes"})["response"]
    assert fed["autoConfirmUser"] is True and fed["autoVerifyEmail"] is True
    with pytest.raises(SignUpDenied):  # trusted IdP, but the domain still has to be on the list
        decide(event("PreSignUp_ExternalProvider", email="eve@evil.example"), {**ENV, "TRUST_IDP_EMAIL": "yes"})


def test_admin_create_unknown_source_and_closed_signup():
    assert decide(event("PreSignUp_AdminCreateUser", email="anyone@else.example"), ENV)["response"][
        "autoConfirmUser"] is False
    with pytest.raises(SignUpDenied):
        decide(event("PreSignUp_Weird"), ENV)
    with pytest.raises(SignUpDenied):
        decide(event(), {})


@pytest.mark.parametrize("entry", [".com", "example", "@bank.example", "*.bank.example", "bank .example"])
def test_invalid_domain_entries_fail_closed(entry):
    with pytest.raises(SignUpDenied, match="temporarily unavailable"):
        decide(event(), {"ALLOWED_EMAIL_DOMAINS": f"bank.example,{entry}"})


def test_lambda_handler_reads_environment(monkeypatch):
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "bank.example")
    monkeypatch.delenv("AUTO_CONFIRM", raising=False)
    assert lambda_handler(event(), None)["response"]["autoConfirmUser"] is False


def test_cli_exit_codes(capsys):
    assert main(["--domains", "bank.example", "ann@bank.example"]) == 0
    assert '"allowed": true' in capsys.readouterr().out
    assert main(["--domains", "bank.example", "ann@bank.example", "eve@evil.example"]) == 1
    assert '"allowed": false' in capsys.readouterr().out
    assert main(["--domains", "bank.example,.com", "ann@bank.example"]) == 2           # invalid entry
    assert main(["--domains", "bank.example", "--source", "PreSignUp_ExternalProvider", "--trust-idp-email",
                 "ann@bank.example"]) == 0
    assert '"autoVerifyEmail": true' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["--domains", "bank.example"])                                               # no address


# ------------------------------------------------------------ end to end
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "presignup_allowlist.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=SCRIPT.parent, capture_output=True, text=True,
                          timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def test_e2e_cli_allowed_denied_and_bad_config():
    ok = run("--domains", "bank.example,.partner.example", "ann@bank.example", "bo@eu.partner.example")
    assert ok.returncode == 0 and ok.stdout.count('"allowed": true') == 2
    assert '"autoVerifyEmail": false' in ok.stdout                           # self sign-up never auto-verifies
    denied = run("--domains", "bank.example", "eve@evil.example")
    assert denied.returncode == 1 and "approved email domains" in denied.stdout
    bad = run("--domains", "bank.example,*.com", "ann@bank.example")
    assert bad.returncode == 2 and "invalid domain entries" in bad.stderr
