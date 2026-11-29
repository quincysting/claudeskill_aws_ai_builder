"""Allow/deny regression table for Cedar policies behind an AgentCore MCP gateway. Stdlib only.

Usage: python policy_smoke_test.py --url https://<gateway-id>.gateway.bedrock-agentcore.REGION.amazonaws.com/mcp \
           --cases fixtures/policy_cases.example.json
       GATEWAY_TOKEN=<access token> python policy_smoke_test.py --url ... --cases ...   # CUSTOM_JWT inbound auth

Cases file: a JSON list of {"label", "tool" (<Target>___<tool>), "arguments" (object), "expect" ("allow"|"deny")}.

A policy denial is "deny" in either form: the gateway guide's result with isError true and a text block
starting "AuthorizeActionException - Tool Execution Denied", or JSON-RPC error -32002 ("Tool Execution
Denied"), observed in testing. Any other JSON-RPC 2.0 result is "allow": a tool's own error (for example
"order not found") is still allowed from the policy's point of view. Everything else is "error", never
"deny" or "allow": other JSON-RPC errors (bad tool name), HTTP 401/403 from the inbound authorizer, a body
that isn't JSON-RPC 2.0, timeouts and network failures. So an auth failure can't pass a deny case or an
allow case. The bearer token is read from the environment, not argv, so it stays out of shell history.
Gateways with AWS_IAM inbound auth need SigV4 signing, which this script doesn't do.

Requests carry the headers of the gateway guide's tools/call example (Accept: application/json,
text/event-stream) without MCP-Protocol-Version, so the gateway applies its default version; an SSE reply
is read for the message whose id matches. No initialize call is sent: the guide calls tools/call directly.

Pick cases that don't change real data: deny cases are blocked before the target runs; for allow cases on
write tools use an id that doesn't exist where the tool reads before it writes, or an idempotent repeat.

Exit codes: 0 every case behaved, 1 a case did not, 2 bad arguments or an unreadable cases file.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Callable

POLICY_DENIED = -32002  # JSON-RPC error code of a denial, observed in testing
DENIED_TEXT = "AuthorizeActionException"  # the gateway guide's denial: a result with isError and this text
EXPECT = ("allow", "deny")


def _failed(status: int | None, message: str) -> dict:
    """Not a JSON-RPC reply: decision() reports it as "error"."""
    return {"error": {"code": status, "message": message}}


def _parse(body: bytes, content_type: str, request_id: object) -> object:
    """A JSON body, or the message answering request_id in an SSE (text/event-stream) body; None if neither."""
    try:
        text = body.decode("utf-8")
        if content_type.lower().startswith("text/event-stream"):
            # ponytail: one data: line per event, as MCP servers send; multi-line data fields aren't joined
            messages = [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]
            return next((m for m in messages if isinstance(m, dict) and m.get("id") == request_id), None)
        return json.loads(text)
    except ValueError:  # UnicodeDecodeError and JSONDecodeError
        return None


def post(url: str, payload: dict, token: str | None = None) -> dict:
    """POST one JSON-RPC request -> the reply dict, or {"error": {...}} for anything that isn't a reply."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, ctype, body = resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as e:  # JSON-RPC errors can come with HTTP 400; authorizers send 401/403
            status, ctype, body = e.code, (e.headers or {}).get("Content-Type", ""), e.read() or b""
    except (OSError, http.client.HTTPException, ValueError) as e:  # URLError, timeouts, IncompleteRead, bad URL
        return _failed(None, f"request failed: {type(e).__name__}: {e}")
    reply = _parse(body, ctype or "", payload.get("id"))
    if not isinstance(reply, dict):
        return _failed(status, f"HTTP {status} with a body that isn't a JSON object")
    if status >= 300 and not isinstance(reply.get("error"), dict):
        # an authorizer's {"message": "Unauthorized"} has no "error" and must never read as allow
        return _failed(status, f"HTTP {status}: {json.dumps(reply)[:90]}")
    return reply


def _denied_result(result: dict) -> bool:
    blocks = result.get("content") if isinstance(result.get("content"), list) else []
    return result.get("isError") is True and any(
        isinstance(b, dict) and str(b.get("text", "")).startswith(DENIED_TEXT) for b in blocks)


def decision(reply: object) -> str:
    """allow | deny | error. Only a JSON-RPC 2.0 reply can be allow or deny; anything else is error."""
    if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0":
        return "error"
    err, result = reply.get("error"), reply.get("result")
    if err is not None:
        return "deny" if isinstance(err, dict) and err.get("code") == POLICY_DENIED else "error"
    if not isinstance(result, dict):
        return "error"
    return "deny" if _denied_result(result) else "allow"


def load_cases(path: str) -> list[dict]:
    """Read and check the cases file; raises ValueError with the first problem found."""
    with open(path, encoding="utf-8") as f:
        cases = json.load(f)
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases file must be a non-empty JSON list")
    for i, c in enumerate(cases, start=1):
        if not isinstance(c, dict) or not isinstance(c.get("label"), str) or not isinstance(c.get("tool"), str):
            raise ValueError(f"case {i}: needs string label and tool")
        if not isinstance(c.get("arguments"), dict):
            raise ValueError(f"case {i}: arguments must be an object")
        if c.get("expect") not in EXPECT:
            raise ValueError(f"case {i}: expect must be one of {EXPECT}")
    return cases


def run(url: str, cases: list[dict], send: Callable[[str, dict], dict]) -> bool:
    ok = True
    for i, c in enumerate(cases, start=1):
        reply = send(url, {"jsonrpc": "2.0", "id": i, "method": "tools/call",
                           "params": {"name": c["tool"], "arguments": c["arguments"]}})
        got = decision(reply)
        ok &= got == c["expect"]
        reply = reply if isinstance(reply, dict) else {}
        err = reply.get("error") if isinstance(reply.get("error"), dict) else {}
        detail = str(err.get("message", "")) or json.dumps(reply.get("result", {}))[:90]
        print(f"{'PASS' if got == c['expect'] else 'FAIL'}  {c['label']:<28} expect={c['expect']:<5} got={got:<5} {detail}")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Allow/deny regression table for Cedar policies on a gateway.")
    parser.add_argument("--url", default=os.environ.get("GATEWAY_URL"), help="gateway MCP URL (or GATEWAY_URL)")
    parser.add_argument("--cases", required=True, help="JSON list of cases")
    args = parser.parse_args(argv)
    if not args.url or not args.url.startswith("https://"):
        print("--url (or GATEWAY_URL) must be an https gateway URL", file=sys.stderr)
        return 2
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError) as e:
        print(f"bad cases file: {e}", file=sys.stderr)
        return 2
    token = os.environ.get("GATEWAY_TOKEN")
    return 0 if run(args.url, cases, lambda u, p: post(u, p, token)) else 1


if __name__ == "__main__":
    sys.exit(main())
