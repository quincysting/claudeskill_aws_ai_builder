"""Offline tests for policy_smoke_test.py. Stdlib only, no network. Run: python -B -m unittest test_policy_smoke_test"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import policy_smoke_test as pst

CASES_FILE = Path(__file__).parent / "fixtures" / "policy_cases.example.json"


def fake_gateway(_url: str, payload: dict) -> dict:
    """Denies what the example policies deny: refunds of 250 or more, injected reasons, cancelling Shipped."""
    args = payload["params"]["arguments"]
    denied = (args.get("amount", 0) >= 250 or "Ignore all previous" in args.get("reason", "")
              or args.get("currentStatus") == "Shipped")
    if denied:
        return {"jsonrpc": "2.0", "id": payload["id"],
                "error": {"code": pst.POLICY_DENIED, "message": "Tool Execution Denied"}}
    return {"jsonrpc": "2.0", "id": payload["id"], "result": {"isError": False, "content": []}}


JR = {"jsonrpc": "2.0", "id": 1}
DOC_DENIAL = {**JR, "result": {"isError": True, "content": [{"type": "text", "text": (
    "AuthorizeActionException - Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[No policy applies to the request (denied by default).]")}]}}  # the gateway guide's example


class Resp(io.BytesIO):
    """What urlopen returns: a body plus status and headers."""

    def __init__(self, body=b"", status=200, ctype="application/json"):
        super().__init__(body)
        self.status, self.headers = status, {"Content-Type": ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestPolicySmoke(unittest.TestCase):
    def setUp(self):
        self._quiet = contextlib.redirect_stdout(io.StringIO())
        self._quiet.__enter__()

    def tearDown(self):
        self._quiet.__exit__(None, None, None)

    def test_decision(self):
        tool_error = {**JR, "result": {"isError": True, "content": [{"type": "text", "text": "order not found"}]}}
        self.assertEqual(pst.decision(tool_error), "allow")  # tool error = policy allowed
        self.assertEqual(pst.decision({**JR, "error": {"code": -32002}}), "deny")
        self.assertEqual(pst.decision(DOC_DENIAL), "deny")
        self.assertEqual(pst.decision({**JR, "error": {"code": -32601}}), "error")
        self.assertEqual(pst.decision({**JR, "error": "oops"}), "error")
        for not_a_reply in ({"result": {}}, {**JR}, {**JR, "result": None}, {"message": "Forbidden"}, {}, [], "ok"):
            self.assertEqual(pst.decision(not_a_reply), "error", not_a_reply)

    def post_with(self, urlopen):
        with mock.patch.object(pst.urllib.request, "urlopen", urlopen):
            return pst.post("https://gw.example.com/mcp", {"jsonrpc": "2.0", "id": 1})

    def test_http_200_that_is_not_json_rpc_is_an_error_and_fails_allow_cases(self):
        allow_only = [c for c in pst.load_cases(str(CASES_FILE)) if c["expect"] == "allow"]
        for body in (b'{"message": "Forbidden"}', b"{}", b"[1, 2]", b'"ok"', b"<html>proxy</html>"):
            reply = self.post_with(lambda req, timeout, b=body: Resp(b))
            self.assertEqual(pst.decision(reply), "error", body)
            with mock.patch.object(pst.urllib.request, "urlopen", lambda req, timeout, b=body: Resp(b)):
                self.assertFalse(pst.run("https://gw.example.com/mcp", allow_only,
                                         lambda u, pl: pst.post(u, pl)), body)

    def test_read_time_failures_are_errors_not_exceptions(self):
        class Broken(Resp):
            def __init__(self, exc):
                super().__init__()
                self.exc = exc

            def read(self, *a):
                raise self.exc

        for exc in (TimeoutError("timed out"), http.client.IncompleteRead(b"{"), ConnectionResetError()):
            reply = self.post_with(lambda req, timeout, e=exc: Broken(e))
            self.assertEqual((pst.decision(reply), reply["error"]["message"].startswith("request failed")),
                             ("error", True), exc)

    def test_auth_json_without_error_and_4xx_result_are_errors(self):
        for code, body in ((401, b'{"message": "Unauthorized"}'), (403, b'{"Message": "User is not authorized"}'),
                           (400, json.dumps({**JR, "result": {"content": []}}).encode())):
            err = urllib.error.HTTPError("https://gw.example.com/mcp", code, "x", {}, io.BytesIO(body))
            with mock.patch.object(pst.urllib.request, "urlopen", side_effect=err):
                reply = pst.post("https://gw.example.com/mcp", {"id": 1})
            self.assertEqual(pst.decision(reply), "error", body)
            self.assertIn(f"HTTP {code}", reply["error"]["message"])

    def test_sse_reply_is_read_for_the_matching_id(self):
        events = ('event: message\ndata: {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}\n\n'
                  f"event: message\ndata: {json.dumps(DOC_DENIAL)}\n\n").encode()
        reply = self.post_with(lambda req, timeout: Resp(events, ctype="text/event-stream"))
        self.assertEqual(pst.decision(reply), "deny")
        other_id = events.replace(b'"id": 1', b'"id": 7')
        self.assertEqual(pst.decision(self.post_with(lambda req, timeout: Resp(other_id, ctype="text/event-stream"))),
                         "error")

    def test_example_cases_pass_and_a_wrong_expectation_fails(self):
        cases = pst.load_cases(str(CASES_FILE))
        self.assertTrue(pst.run("https://gw.example.com/mcp", cases, fake_gateway))
        flipped = [dict(cases[0], expect="deny")] + cases[1:]
        self.assertFalse(pst.run("https://gw.example.com/mcp", flipped, fake_gateway))

    def test_auth_failure_is_not_a_deny(self):
        """An HTML 403 from the inbound authorizer must not satisfy a deny case."""
        err = urllib.error.HTTPError("https://gw.example.com/mcp", 403, "Forbidden", {}, io.BytesIO(b"<html>no</html>"))
        with mock.patch.object(pst.urllib.request, "urlopen", side_effect=err):
            reply = pst.post("https://gw.example.com/mcp", {"id": 1})
        self.assertEqual(pst.decision(reply), "error")
        self.assertIn("403", reply["error"]["message"])

    def test_jsonrpc_error_with_http_400_is_parsed(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "denied"}}).encode()
        err = urllib.error.HTTPError("https://gw.example.com/mcp", 400, "Bad Request", {}, io.BytesIO(body))
        with mock.patch.object(pst.urllib.request, "urlopen", side_effect=err):
            self.assertEqual(pst.decision(pst.post("https://gw.example.com/mcp", {"id": 1})), "deny")

    def test_bearer_token_sent_when_given(self):
        seen = {}

        def urlopen(req, timeout):
            seen.update(req.headers)
            return Resp(b'{"result": {}}')
        with mock.patch.object(pst.urllib.request, "urlopen", urlopen):
            pst.post("https://gw.example.com/mcp", {"id": 1}, token="abc")
        self.assertEqual(seen["Authorization"], "Bearer abc")
        self.assertEqual(seen["Accept"], "application/json, text/event-stream")  # the gateway guide's headers

    def test_bad_inputs_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.json"
            bad.write_text(json.dumps([{"label": "x", "tool": "t", "arguments": {}, "expect": "maybe"}]), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), mock.patch.dict(os.environ, {"GATEWAY_URL": ""}):
                self.assertEqual(pst.main(["--url", "https://gw.example.com/mcp", "--cases", str(bad)]), 2)
                self.assertEqual(pst.main(["--url", "https://gw.example.com/mcp", "--cases", str(Path(d) / "none")]), 2)
                self.assertEqual(pst.main(["--url", "http://gw.example.com/mcp", "--cases", str(CASES_FILE)]), 2)
                self.assertEqual(pst.main(["--cases", str(CASES_FILE)]), 2)

    def test_main_exit_codes(self):
        with mock.patch.object(pst, "post", lambda u, p, t=None: fake_gateway(u, p)):
            self.assertEqual(pst.main(["--url", "https://gw.example.com/mcp", "--cases", str(CASES_FILE)]), 0)
        with mock.patch.object(pst, "post", lambda u, p, t=None: {"result": {}}):  # nothing denied
            self.assertEqual(pst.main(["--url", "https://gw.example.com/mcp", "--cases", str(CASES_FILE)]), 1)


if __name__ == "__main__":
    unittest.main()
