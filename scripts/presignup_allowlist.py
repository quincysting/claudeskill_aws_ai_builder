"""Cognito Pre sign-up trigger that allow-lists email domains and never auto-verifies self sign-ups.

A trigger that sets autoConfirmUser, autoVerifyEmail and autoVerifyPhone for every sign-up lets anyone register
an address they don't own. With email as a sign-in alias it is worse: auto-verifying moves an existing user's
email alias to the new user (see the Cognito pre sign-up trigger docs). This handler instead:

- denies sign-up unless the email domain is allow-listed (ALLOWED_EMAIL_DOMAINS, comma list; a leading '.'
  also allows subdomains, e.g. ".example.com");
- auto-confirms allow-listed self sign-ups only when AUTO_CONFIRM=true. The default leaves confirmation to the
  emailed code. AUTO_CONFIRM=true gives up proof of mailbox ownership (anyone can register ceo@<allowed
  domain>), so pair it with another check, such as an invite code in validationData or a customer lookup;
- never auto-verifies phone numbers. Federated sign-ups (PreSignUp_ExternalProvider) are refused unless
  TRUST_IDP_EMAIL=true: the domain check reads the email the IdP sends, which is only as good as that IdP's own
  verification. Set it only when every IdP on the user pool verifies email (your own SAML or OIDC IdP, say);
  then the user is confirmed and the email marked verified;
- leaves PreSignUp_AdminCreateUser alone: admins create those users on purpose;
- refuses every sign-up when ALLOWED_EMAIL_DOMAINS holds an invalid entry ('@', '*', or a bare TLD such as
  '.com') instead of guessing. There is no public-suffix check: '.co.uk' or '.github.io' pass validation and
  would open sign-up to every domain under them.
Raising an exception makes Cognito reject the sign-up with that message. Pre sign-up doesn't run when a user
later changes `email`, so also remove `email` from the app client's write attributes, or re-check it elsewhere.

- `decide(event, env)`: the event with response flags set, or SignUpDenied.
- `lambda_handler(event, context)`: the Lambda entry point (reads os.environ).
- `parse_domains(text)` / `domain_allowed(email, domains)`: the allow-list itself.
- CLI, to try an allow-list before you deploy it:
    python presignup_allowlist.py --domains "example.com,.partner.example" ann@example.com eve@evil.example
    python presignup_allowlist.py --domains example.com --source PreSignUp_ExternalProvider --trust-idp-email a@example.com

Exit codes (CLI): 0 every address allowed, 1 at least one denied, 2 bad arguments or an invalid domain entry.
Python 3.10+, standard library only. Test: python -m pytest -q test_presignup_allowlist.py
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys

_EMAIL = re.compile(r"^[^@\s]+@([A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+)$")
_DOMAIN_ENTRY = re.compile(r"\.?[a-z0-9-]+(\.[a-z0-9-]+)+")
_TRUE = {"1", "true", "yes", "on"}
SOURCES = ("PreSignUp_SignUp", "PreSignUp_ExternalProvider", "PreSignUp_AdminCreateUser")
log = logging.getLogger(__name__)


class SignUpDenied(Exception):
    """Raised to make Cognito reject the sign-up."""


def _flag(env: dict, name: str) -> bool:
    return str(env.get(name, "")).strip().lower() in _TRUE


def parse_domains(text: str) -> tuple[list[str], list[str]]:
    """(valid entries, invalid entries) from a comma list."""
    domains = [d.strip().lower() for d in str(text or "").split(",") if d.strip()]
    return [d for d in domains if _DOMAIN_ENTRY.fullmatch(d)], [d for d in domains if not _DOMAIN_ENTRY.fullmatch(d)]


def allowed_domains(env: dict) -> list[str]:
    domains, bad = parse_domains(env.get("ALLOWED_EMAIL_DOMAINS", ""))
    if bad:
        log.error("invalid ALLOWED_EMAIL_DOMAINS entries: %s", bad)
        raise SignUpDenied("Sign-up is temporarily unavailable")  # fail closed; details only in the log
    return domains


def domain_allowed(email: str, domains: list[str]) -> bool:
    m = _EMAIL.match(email.strip())
    if not m:
        return False
    host = m.group(1).lower()
    for d in domains:
        if d.startswith("."):
            if host == d[1:] or host.endswith(d):
                return True
        elif host == d:
            return True
    return False


def decide(event: dict, env: dict) -> dict:
    """Return the event with response flags set, or raise SignUpDenied."""
    source = event.get("triggerSource", "")
    response = event.setdefault("response", {})
    response.update(autoConfirmUser=False, autoVerifyEmail=False, autoVerifyPhone=False)
    if source == "PreSignUp_AdminCreateUser":
        return event  # admins create users deliberately
    attrs = (event.get("request") or {}).get("userAttributes") or {}
    email = str(attrs.get("email", ""))
    domains = allowed_domains(env)
    if not domains:
        raise SignUpDenied("Sign-up is closed (no allowed email domains configured)")
    if not domain_allowed(email, domains):
        raise SignUpDenied("Sign-up is limited to approved email domains")
    if source == "PreSignUp_ExternalProvider":
        if not _flag(env, "TRUST_IDP_EMAIL"):  # the allow-list would rest on an email nobody verified
            raise SignUpDenied("Federated sign-up is not enabled")
        response["autoConfirmUser"] = True
        response["autoVerifyEmail"] = True
    elif source == "PreSignUp_SignUp":
        response["autoConfirmUser"] = _flag(env, "AUTO_CONFIRM")
    else:
        raise SignUpDenied(f"Unexpected trigger source {source!r}")
    return event


def lambda_handler(event: dict, context: object) -> dict:
    return decide(event, dict(os.environ))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Try a Pre sign-up allow-list on email addresses.")
    ap.add_argument("emails", nargs="+")
    ap.add_argument("--domains", required=True, help="the ALLOWED_EMAIL_DOMAINS value")
    ap.add_argument("--source", choices=SOURCES, default="PreSignUp_SignUp")
    ap.add_argument("--auto-confirm", action="store_true", help="as AUTO_CONFIRM=true")
    ap.add_argument("--trust-idp-email", action="store_true", help="as TRUST_IDP_EMAIL=true")
    args = ap.parse_args(argv)
    _, bad = parse_domains(args.domains)
    if bad:
        print(f"invalid domain entries: {', '.join(bad)}", file=sys.stderr)
        return 2
    env = {"ALLOWED_EMAIL_DOMAINS": args.domains, "AUTO_CONFIRM": str(args.auto_confirm),
           "TRUST_IDP_EMAIL": str(args.trust_idp_email)}
    denied = 0
    for email in args.emails:
        event = {"triggerSource": args.source, "request": {"userAttributes": {"email": email}}}
        try:
            print(json.dumps({"email": email, "allowed": True, **decide(event, env)["response"]}))
        except SignUpDenied as exc:
            denied += 1
            print(json.dumps({"email": email, "allowed": False, "reason": str(exc)}))
    return 1 if denied else 0


if __name__ == "__main__":
    sys.exit(main())
