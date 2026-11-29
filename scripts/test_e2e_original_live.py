"""End-to-end tests of the original scripts' live paths, offline: moto where it emulates the AWS calls, botocore's
Stubber on real boto3 clients where it doesn't (Bedrock runtime and agent runtime: requests and canned replies are
checked against the service model), and local HTTP(S) servers for an OIDC IdP, an MCP gateway and the deployed
summarization API. Fake AWS credentials are set inside each test only; nothing reaches AWS or the internet.

What runs against what:
- moto: DynamoDB (dynamodb_state, genai_telemetry's ledger, jwt_authorizer's audit rows), EC2 VPC endpoints
  (secure_sm_catalog), Firehose to S3 (firehose_transform's output), Step Functions (asl_lint on describe output),
  Bedrock Agent GetKnowledgeBase (kb_rag).
- Stubber: ApplyGuardrail, Retrieve, Converse, GetFoundationModel and GetInferenceProfile.
- Plain fakes: AgentCore CreateEvaluator (this botocore has no CreateEvaluator, and moto doesn't emulate AgentCore).
- Local TLS IdP: discovery, JWKS and RFC 8693 token exchange for jwt_authorizer.handler and obo_exchange.delegate.

Needs moto, boto3 and cryptography; each test skips without what it needs.
Run: python -m pytest -q test_e2e_original_live.py
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import enum
import http.server
import ipaddress
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
FAKE_AWS = {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
            "AWS_DEFAULT_REGION": "us-east-1"}
BLOCKED = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "GATEWAY_"))}
BLOCKED.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
MODEL = "us.amazon.nova-2-lite-v1:0"


# ---------- helpers ----------
@pytest.fixture
def aws(monkeypatch):
    """moto for every AWS call in the test, with fake credentials set for this test only."""
    moto = pytest.importorskip("moto")
    pytest.importorskip("boto3")
    for k, v in FAKE_AWS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        yield


def stubbed(service: str):
    """A real boto3 client whose calls are answered by botocore's Stubber (params and replies are validated)."""
    pytest.importorskip("boto3")
    import boto3
    from botocore.stub import Stubber

    client = boto3.client(service, region_name="us-east-1", aws_access_key_id="testing",
                          aws_secret_access_key="testing")
    stub = Stubber(client)
    stub.activate()
    return client, stub


@pytest.fixture(scope="module")
def tls_cert(tmp_path_factory):
    """A self-signed certificate for 127.0.0.1: (cert.pem, key.pem)."""
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    d = tmp_path_factory.mktemp("tls")
    (d / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    return str(d / "cert.pem"), str(d / "key.pem")


@contextlib.contextmanager
def serve(handler, tls=None):
    """handler(method, path, headers, body) -> (status, dict | str). Yields the base URL."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, payload = handler(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            data = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _reply

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def trust(monkeypatch, cert: str) -> None:
    """Make urllib.request.urlopen in this process trust the local server's certificate (restored afterwards)."""
    monkeypatch.setattr(urllib.request, "_opener", None)
    ctx = ssl.create_default_context(cafile=cert)
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)))


def run_cli(script: str, *args, **env: str) -> tuple[int, str, str]:
    r = subprocess.run([sys.executable, f"{script}.py", *map(str, args)], cwd=HERE, capture_output=True, text=True,
                       encoding="utf-8", timeout=120, env={**BLOCKED, **env})
    return r.returncode, r.stdout, r.stderr


def table(name: str, pk: str, sk: str | None = None):
    import boto3

    keys = [{"AttributeName": pk, "KeyType": "HASH"}] + ([{"AttributeName": sk, "KeyType": "RANGE"}] if sk else [])
    attrs = [{"AttributeName": a, "AttributeType": "S"} for a in (pk, sk) if a]
    return boto3.resource("dynamodb").create_table(TableName=name, KeySchema=keys, AttributeDefinitions=attrs,
                                                   BillingMode="PAY_PER_REQUEST")


# ---------- dynamodb_state ----------
class Stage(str, enum.Enum):
    TRIAGE, APPROVED, REJECTED = "triage", "approved", "rejected"


@dataclass
class Case:  # module level: dynamodb_state reads the type hints from this module's globals
    request_id: str
    state: Stage
    amount: Decimal
    notes: list[str] = field(default_factory=list)


def test_dynamodb_state_registry_and_checkpoints_on_moto(aws):
    import dynamodb_state as ds

    table("AgentCards", "agent_name")
    checkpoints = table("Checkpoints", "request_id")
    registry = ds.AgentCardRegistry(ds.dynamodb_table("AgentCards"))
    registry.register(ds.AgentCard("refunds-v1", ["refunds"], version="1.0"), lambda case: "old")
    registry.register(ds.AgentCard("refunds-v2", ["refunds"], version="2.1"), lambda case: f"ok {case.request_id}")
    found = registry.discover_by_capability("refunds", min_version="2.0")
    assert found.card.agent_name == "refunds-v2"
    other_process = ds.AgentCardRegistry(ds.dynamodb_table("AgentCards"))  # sees the card, has no binding
    with pytest.raises(ds.AgentNotFoundError, match="no invoke binding"):
        other_process.discover_by_capability("refunds", "2.0").invoke_fn(None)

    store = ds.CheckpointStore(ds.dynamodb_table("Checkpoints"), Case)
    assert store.save(Case("req-1", Stage.TRIAGE, Decimal("120.50"))) == 1
    (a, va), (b, vb) = store.load("req-1"), store.load("req-1")  # two workers pick up the same case
    a.state, b.state = Stage.APPROVED, Stage.REJECTED
    assert store.save(a, expected_version=va) == 2
    with pytest.raises(ds.StaleCheckpointError):
        store.save(b, expected_version=vb)  # the slower worker must reload and decide again
    assert store.load("req-1") == (Case("req-1", Stage.APPROVED, Decimal("120.50")), 2)
    with pytest.raises(ds.CheckpointSchemaError, match="schema_version is 1"):
        ds.CheckpointStore(ds.dynamodb_table("Checkpoints"), Case, schema_version=2).load("req-1")
    newer = json.dumps({"request_id": "req-2", "state": "triage", "amount": "1", "notes": [], "added_later": 1})
    checkpoints.put_item(Item={"request_id": "req-2", "version": 1, "schema_version": 1, "checkpoint_json": newer})
    with pytest.raises(ds.CheckpointSchemaError, match="added_later"):  # refused, not silently dropped
        store.load("req-2")


# ---------- firehose_transform ----------
def test_firehose_transform_round_trip_to_s3(aws, monkeypatch):
    """Firehose's Lambda call is simulated with its documented event shape (moto doesn't invoke processors);
    the Ok records then go through a moto delivery stream into S3 and come back one JSON object per line."""
    import boto3

    import firehose_transform as ft

    event = json.loads((FIX / "firehose_transform" / "transformation_event.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(ft, "EMIT_PARTITION_KEYS", True)
    out = ft.handler(event, None)["records"]
    assert [r["recordId"] for r in out] == [r["recordId"] for r in event["records"]]
    assert {r["recordId"]: r["result"] for r in out} == {
        "rec-1": "Ok", "rec-2": "Ok", "rec-3": "ProcessingFailed", "rec-4": "ProcessingFailed",
        "rec-5": "ProcessingFailed"}  # not base64, not an object, a timestamp without a timezone
    by_id = {r["recordId"]: r for r in out}
    assert by_id["rec-1"]["metadata"]["partitionKeys"] == {"year": "2026", "month": "11", "day": "29"}
    assert by_id["rec-2"]["metadata"]["partitionKeys"]["day"] == "29"  # 01:30+02:00 is the 29th in UTC
    assert all(by_id[r["recordId"]]["data"] == r["data"] for r in event["records"][2:])  # failed: original data

    monkeypatch.setattr(ft, "EMIT_PARTITION_KEYS", False)
    assert ft.handler(event, None)["records"][4]["result"] == "Ok"  # naive timestamps only matter for partitioning

    s3, firehose = boto3.client("s3"), boto3.client("firehose")
    s3.create_bucket(Bucket="example-bucket")
    firehose.create_delivery_stream(DeliveryStreamName="example-stream", DeliveryStreamType="DirectPut",
                                    ExtendedS3DestinationConfiguration={
                                        "RoleARN": "arn:aws:iam::111122223333:role/ExampleFirehoseRole",
                                        "BucketARN": "arn:aws:s3:::example-bucket", "Prefix": "events/"})
    ok = [r for r in out if r["result"] == "Ok"]
    firehose.put_record_batch(DeliveryStreamName="example-stream",
                              Records=[{"Data": base64.b64decode(r["data"])} for r in ok])
    (obj,) = s3.list_objects_v2(Bucket="example-bucket", Prefix="events/")["Contents"]
    lines = s3.get_object(Bucket="example-bucket", Key=obj["Key"])["Body"].read().decode().splitlines()
    rows = [json.loads(line) for line in lines]
    assert [r["order_id"] for r in rows] == ["o-1", "o-2"]
    assert all(r["processed_at"].endswith("Z") for r in rows)


# ---------- genai_telemetry ----------
def test_genai_telemetry_cost_ledger_on_moto(aws, caplog):
    import genai_telemetry as gt

    runtime, stub = stubbed("bedrock-runtime")
    stub.add_response("converse", {
        "output": {"message": {"role": "assistant", "content": [{"text": "Hello."}]}}, "stopReason": "end_turn",
        "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 1020, "cacheReadInputTokens": 900,
                  "cacheWriteInputTokens": 0},
        "metrics": {"latencyMs": 12}})
    reply = runtime.converse(modelId=MODEL, messages=[{"role": "user", "content": [{"text": "Hi"}]}])
    attrs = gt.usage_attributes(reply["usage"])
    assert attrs == {gt.INPUT: 1000, gt.OUTPUT: 20, gt.CACHE_READ: 900, gt.CACHE_WRITE: 0}
    prices = {"input": 0.06, "output": 0.24, "cache_read": 0.015, "cache_write": 0.075}
    cost = gt.cost_usd(attrs, prices)
    assert cost == pytest.approx((100 * 0.06 + 20 * 0.24 + 900 * 0.015) / 1000)

    ledger = table("Ledger", "call_id")
    item = {"call_id": "c-1", "cost_usd": Decimal(str(cost)), **{k.replace(".", "_"): v for k, v in attrs.items()}}
    assert gt.best_effort("ledger", ledger.put_item, Item=item) is True
    assert ledger.get_item(Key={"call_id": "c-1"})["Item"]["cost_usd"] == Decimal(str(cost))
    import boto3

    before = gt.DROPPED["ledger"]
    missing = boto3.resource("dynamodb").Table("NoSuchLedger")
    with caplog.at_level("WARNING", logger="genai_telemetry"):
        assert gt.best_effort("ledger", missing.put_item, Item={"call_id": "c-2"}) is False  # never raises
    assert gt.DROPPED["ledger"] == before + 1
    assert {"telemetry_dropped": "ledger", "error": "ResourceNotFoundException"} in [
        json.loads(r.getMessage()) for r in caplog.records if r.name == "genai_telemetry"]
    stub.assert_no_pending_responses()


# ---------- jwt_authorizer and obo_exchange against a local IdP ----------
def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class LocalIdP:
    """Discovery, JWKS and RFC 8693 token exchange, Keycloak-style (audience via an aud-<hop> client scope)."""

    CLIENTS = {"payments-agent": {"secret": "s3cret", "audiences": {"accounts-api"}, "roles": {"accounts.write"}}}

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.rsa = rsa
        self.keys = {"k1": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
        self.issuer, self.jwks_fetches, self.extra_scope = "", 0, ""

    def rotate(self, kid: str) -> None:
        self.keys = {kid: self.rsa.generate_private_key(public_exponent=65537, key_size=2048)}

    def jwks(self) -> list[dict]:
        out = []
        for kid, key in self.keys.items():
            pub = key.public_key().public_numbers()
            out.append({"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
                        "n": _b64u(pub.n.to_bytes(256, "big")), "e": _b64u(pub.e.to_bytes(3, "big"))})
        return out

    def mint(self, kid: str | None = None, **claims) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        kid = kid or next(iter(self.keys))
        now = int(time.time())
        body = {"iss": self.issuer, "iat": now - 5, "exp": now + 295, "typ": "Bearer", **claims}
        signing_input = (f"{_b64u(json.dumps({'alg': 'RS256', 'typ': 'JWT', 'kid': kid}).encode())}."
                         f"{_b64u(json.dumps(body).encode())}")
        sig = self.keys[kid].sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64u(sig)}"

    def user_token(self, **over) -> str:
        return self.mint(**{"sub": "u-123", "preferred_username": "user-a", "aud": "payments-agent",
                            "client_id": "web-app", "subject_type": "human",
                            "scope": "openid email accounts.read accounts.write", **over})

    def handle(self, method, path, headers, body):
        if method == "GET" and path == "/realms/demo/.well-known/openid-configuration":
            return 200, {"issuer": self.issuer, "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
                         "token_endpoint": f"{self.issuer}/protocol/openid-connect/token"}
        if method == "GET" and path == "/realms/demo/protocol/openid-connect/certs":
            self.jwks_fetches += 1
            return 200, {"keys": self.jwks()}
        if method == "POST" and path == "/realms/demo/protocol/openid-connect/token":
            return self._exchange({k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()})
        return 404, {"error": "not_found"}

    def _exchange(self, form):
        import jwt_authorizer as authz
        import obo_exchange as obo

        client = self.CLIENTS.get(form.get("client_id"))
        if not client or form.get("client_secret") != client["secret"]:
            return 401, {"error": "invalid_client"}
        if form.get("grant_type") != obo.TOKEN_EXCHANGE:
            return 400, {"error": "unsupported_grant_type"}
        _, subject, _ = authz.verify_rs256(form.get("subject_token", ""), self.jwks())
        if subject is None:
            return 400, {"error": "invalid_token"}
        audience, requested = form.get("audience"), set(form.get("scope", "").split())
        if audience not in client["audiences"] or f"aud-{audience}" not in requested:
            return 400, {"error": "invalid_scope", "error_description": f"client may not mint aud {audience}"}
        scope = ((requested - {f"aud-{audience}"}) & set(subject["scope"].split())) | set(self.extra_scope.split())
        token = self.mint(sub=subject["sub"], preferred_username=subject.get("preferred_username"), aud=audience,
                          client_id=form["client_id"], subject_type=subject.get("subject_type"),
                          scope=" ".join(sorted(scope)),
                          resource_access={audience: {"roles": sorted(scope & client["roles"])}})
        return 200, {"access_token": token, "token_type": "Bearer", "issued_token_type": obo.ACCESS_TOKEN}


@pytest.fixture
def idp(tls_cert, monkeypatch):
    provider = LocalIdP()
    with serve(provider.handle, tls_cert) as base:
        provider.issuer = f"{base}/realms/demo"
        trust(monkeypatch, tls_cert[0])
        yield provider


@pytest.fixture
def authorizer(aws, idp, monkeypatch):
    """jwt_authorizer configured from env against the local IdP, auditing into a moto table."""
    import jwt_authorizer as authz

    env = {"OIDC_DISCOVERY_URL": f"{idp.issuer}/.well-known/openid-configuration", "EXPECTED_ISS": idp.issuer,
           "RESOURCE_NAME": "accounts-api", "REQUIRED_SCOPE": "accounts.write", "AUDIT_TABLE": "AuthzAudit",
           "MAX_SCOPE_FOR_ACTOR": json.dumps({"payments-agent": ["accounts.write"]}),
           "ALLOWED_SUBJECT_TYPES": '["human"]', "SUBJECT_HASH_KEY": "test-hash-key"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(authz, "_JWKS", {"keys": None, "ts": 0.0})
    monkeypatch.setattr(authz, "STATS", {"audit_write_failures": 0})
    authz._ddb_audit.cache_clear()  # its boto3 client must be created inside this test's moto mock
    audit = table("AuthzAudit", "trace_id", "seq")
    yield authz, audit
    authz._ddb_audit.cache_clear()


def _bearer(token: str) -> dict:
    return {"headers": {"Authorization": f"Bearer {token}", "X-Trace-Id": "caller-trace-0001"}}


def test_jwt_authorizer_handler_with_local_idp_and_moto_audit(authorizer, idp, capsys):
    authz, audit = authorizer
    good = dict(aud="accounts-api", client_id="payments-agent", scope="accounts.write",
                resource_access={"accounts-api": {"roles": ["accounts.write"]}})
    allowed = authz.handler(_bearer(idp.user_token(**good)), None)
    assert allowed["isAuthorized"] is True
    assert (allowed["context"]["user_sub"], allowed["context"]["caller_trace_id"]) == ("u-123", "caller-trace-0001")
    expired = authz.handler(_bearer(idp.user_token(**good, iat=int(time.time()) - 400, exp=int(time.time()) - 100)), None)
    assert (expired["isAuthorized"], expired["context"]["reason"]) == (False, "token_expired")
    wrong_aud = authz.handler(_bearer(idp.user_token(scope="accounts.write")), None)  # aud payments-agent
    assert wrong_aud["context"]["reason"] == "wrong_audience"

    rows = {r["trace_id"]: r for r in audit.scan()["Items"]}
    assert rows[allowed["context"]["trace_id"]]["result"] == "allow"
    assert rows[allowed["context"]["trace_id"]]["sub_hash"] == authz.subject_hash("u-123", "test-hash-key")
    assert {r["reason"] for r in rows.values()} == {"ok", "token_expired", "wrong_audience"}
    assert not any("u-123" in json.dumps(r, default=str) or "user-a" in json.dumps(r, default=str)
                   for r in rows.values())  # pseudonymised
    assert idp.jwks_fetches == 1

    idp.rotate("k2")
    rotated = idp.user_token(**good)
    assert authz.handler(_bearer(rotated), None)["context"]["reason"] == "unknown_kid"  # inside the refresh floor
    authz._JWKS["ts"] -= authz.JWKS_REFRESH_FLOOR_S + 1
    assert authz.handler(_bearer(rotated), None)["isAuthorized"] is True  # one refetch picks up k2
    assert idp.jwks_fetches == 2

    audit.delete()
    failed = authz.handler(_bearer(rotated), None)
    assert (failed["isAuthorized"], failed["context"]["reason"]) == (False, "audit_unavailable")
    assert authz.STATS["audit_write_failures"] == 1
    assert '"event": "audit_write_failed"' in capsys.readouterr().out


def test_obo_delegate_then_resource_server_accepts_the_new_token(authorizer, idp):
    import obo_exchange as obo

    authz, _ = authorizer
    endpoint = f"{idp.issuer}/protocol/openid-connect/token"
    hops: list[dict] = []
    inbound = idp.user_token()  # the user's token, addressed to payments-agent
    kwargs = dict(token_endpoint=endpoint, client_id="payments-agent", client_secret="s3cret", trace_id="t-obo-1")
    new = obo.delegate(inbound, "accounts-api", "accounts.write accounts.admin", audit=hops.append, **kwargs)
    claims = obo.decode_claims(new)
    assert (claims["sub"], claims["aud"], claims["scope"]) == ("u-123", "accounts-api", "accounts.write")
    assert hops[0]["hop"] == "payments-agent->accounts-api" and "u-123" not in json.dumps(hops)
    assert obo.check_chain([obo.hop_record("user->payments-agent", inbound), hops[0]]) == []

    decision = authz.handler(_bearer(new), None)
    assert decision["isAuthorized"] is True
    assert decision["context"]["effective_scopes"] == "accounts.write"

    with pytest.raises(urllib.error.HTTPError) as refused:  # this client has no aud-payments-api scope
        obo.delegate(inbound, "payments-api", "accounts.write", audit=hops.append, **kwargs)
    assert refused.value.code == 400
    with pytest.raises(PermissionError, match="holds none of"):
        obo.delegate(inbound, "accounts-api", "payments.write", audit=hops.append, **kwargs)
    idp.extra_scope = "accounts.admin"  # an IdP that widens scope on exchange
    with pytest.raises(PermissionError, match=r"scope widened: \['accounts.admin'\]"):
        obo.delegate(inbound, "accounts-api", "accounts.write", audit=hops.append, **kwargs)
    idp.extra_scope = ""

    def broken_audit(_row):
        raise RuntimeError("table unavailable")

    with pytest.raises(obo.AuditError):
        obo.delegate(inbound, "accounts-api", "accounts.write", audit=broken_audit, **kwargs)
    assert len(hops) == 1  # refused hops wrote no audit row


# ---------- secure_sm_catalog ----------
def test_secure_sm_catalog_on_moto_vpc(aws, tmp_path, capsys):
    import boto3

    import secure_sm_catalog as m

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24")["Subnet"]["SubnetId"]
    sg = ec2.create_security_group(GroupName="endpoints", Description="443 from the VPC", VpcId=vpc)["GroupId"]
    rtb = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
    region = ["--region", "us-east-1"]

    assert m.main(["ecr-gaps", "--vpc-id", vpc, *region]) == 1
    assert capsys.readouterr().out.count("com.amazonaws.us-east-1.") == 3
    ids = {}
    for short, kw in (("ecr.api", dict(subnet_ids=[subnet], sg_ids=[sg])),
                      ("ecr.dkr", dict(subnet_ids=[subnet], sg_ids=[sg])), ("s3", dict(route_table_ids=[rtb]))):
        req = m.endpoint_request(vpc, m.service_name("us-east-1", short), name=short, **kw)
        ids[short] = ec2.create_vpc_endpoint(**req)["VpcEndpoint"]["VpcEndpointId"]
    assert m.main(["ecr-gaps", "--vpc-id", vpc, *region]) == 0
    assert "all present" in capsys.readouterr().out
    check = ["check-endpoint", "--vpc-id", vpc, "--service", m.service_name("us-east-1", "ecr.dkr"), *region]
    assert m.main([*check, "--subnet-id", subnet, "--sg-id", sg, "--private-dns", "on"]) == 0
    assert m.main([*check, "--subnet-id", "subnet-0other", "--private-dns", "off"]) == 1
    assert "missing subnet(s) ['subnet-0other']; private DNS is on, expected off" in capsys.readouterr().out

    assert m.main(["policy", "ecr", "--vpce-id", ids["ecr.api"], "--vpce-id", ids["ecr.dkr"],
                   "--exempt-principal-arn", "arn:aws:iam::111122223333:role/Admin"]) == 0
    policy = tmp_path / "ecr_policy.json"
    policy.write_text(capsys.readouterr().out, encoding="utf-8")
    assert m.main(["audit-policy", str(policy), "--vpc-id", vpc, *region]) == 0
    capsys.readouterr()
    ec2.delete_vpc_endpoints(VpcEndpointIds=[ids["ecr.dkr"]])
    assert m.main(["audit-policy", str(policy), "--vpc-id", vpc, *region]) == 1
    assert f"{ids['ecr.dkr']} is not an endpoint in this VPC" in capsys.readouterr().out
    assert m.main(["ecr-gaps", "--vpc-id", vpc, *region]) == 1
    assert capsys.readouterr().out.strip() == "com.amazonaws.us-east-1.ecr.dkr (Interface)"


# ---------- asl_lint on describe-state-machine output ----------
def test_asl_lint_reads_the_definition_step_functions_returns(aws):
    import boto3

    sfn = boto3.client("stepfunctions")
    for name, expected in (("polled_pipeline", 0), ("resultpath_bug_pipeline", 1)):
        text = (FIX / "asl_lint" / f"{name}.json").read_text(encoding="utf-8")
        arn = sfn.create_state_machine(name=name, definition=text,
                                       roleArn="arn:aws:iam::111122223333:role/ExampleStatesRole")["stateMachineArn"]
        definition = sfn.describe_state_machine(stateMachineArn=arn)["definition"]  # --query definition
        r = subprocess.run([sys.executable, "asl_lint.py", "-"], cwd=HERE, input=definition, capture_output=True,
                           text=True, timeout=60, env=BLOCKED)
        assert r.returncode == expected, r.stdout + r.stderr


# ---------- kb_rag ----------
def _converse_reply(text: str, stop: str = "end_turn") -> dict:
    return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}}, "stopReason": stop,
            "usage": {"inputTokens": 200, "outputTokens": 12, "totalTokens": 212}, "metrics": {"latencyMs": 40}}


def test_kb_rag_cli_with_moto_kb_and_stubbed_runtime(aws, capsys):
    import boto3
    from botocore.stub import ANY

    import kb_rag as kr

    agent = boto3.client("bedrock-agent")
    kb_id = agent.create_knowledge_base(
        name="faq", roleArn="arn:aws:iam::111122223333:role/ExampleKbRole",
        knowledgeBaseConfiguration={"type": "VECTOR", "vectorKnowledgeBaseConfiguration": {
            "embeddingModelArn": "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"}},
        storageConfiguration={"type": "OPENSEARCH_SERVERLESS", "opensearchServerlessConfiguration": {
            "collectionArn": "arn:aws:aoss:us-east-1:111122223333:collection/example", "vectorIndexName": "faq",
            "fieldMapping": {"vectorField": "v", "textField": "t", "metadataField": "m"}}})["knowledgeBase"]["knowledgeBaseId"]
    art, art_stub = stubbed("bedrock-agent-runtime")
    rt, rt_stub = stubbed("bedrock-runtime")
    clients = {"bedrock-agent": agent, "bedrock-agent-runtime": art, "bedrock-runtime": rt}
    chunk = {"content": {"type": "TEXT", "text": "Q: What is SageMaker Autopilot? A: An AutoML capability."},
             "score": 0.71, "location": {"type": "S3", "s3Location": {"uri": "s3://example-bucket/faq.csv"}}}

    def retrieve(question, results):
        art_stub.add_response("retrieve", {"retrievalResults": results}, {
            "knowledgeBaseId": kb_id, "retrievalQuery": {"text": question},
            "retrievalConfiguration": {"vectorSearchConfiguration": {"numberOfResults": 3}}})  # VECTOR, from moto

    def answer(text, stop="end_turn"):
        rt_stub.add_response("converse", _converse_reply(text, stop), {
            "modelId": MODEL, "messages": ANY, "inferenceConfig": {"temperature": 0, "maxTokens": 512}})

    def run(*questions):
        args = ["--kb-id", kb_id, "--model", MODEL]
        for flag, q in questions:
            args += [flag, q]
        code = kr.main(args, clients=clients)
        out = capsys.readouterr().out
        return code, json.loads(out) if code != 2 else out

    retrieve("What is SageMaker Autopilot?", [chunk])
    answer("Autopilot is an AutoML capability.")
    retrieve("What is the capital of France?", [])  # nothing retrieved: no model call
    code, report = run(("--answerable", "What is SageMaker Autopilot?"),
                       ("--unanswerable", "What is the capital of France?"))
    assert (code, report["checked"], report["refused"], report["answered"]) == (0, 2, [], [])

    retrieve("What is SageMaker Autopilot?", [chunk])  # answerable questions run first
    answer("I don’t know")
    retrieve("Is SageMaker a decision tree?", [chunk])
    answer("No, it is a service.")  # answered from general knowledge
    code, report = run(("--unanswerable", "Is SageMaker a decision tree?"),
                       ("--answerable", "What is SageMaker Autopilot?"))
    assert code == 1
    assert report["answered"] == [{"question": "Is SageMaker a decision tree?", "answer": "No, it is a service."}]
    assert report["refused"] == ["What is SageMaker Autopilot?"]

    retrieve("What is SageMaker Autopilot?", [chunk])
    answer("Autopilot is", stop="max_tokens")
    code, report = run(("--answerable", "What is SageMaker Autopilot?"))
    assert (code, report["truncated"]) == (1, ["What is SageMaker Autopilot?"])

    art_stub.add_client_error("retrieve", service_error_code="AccessDeniedException", http_status_code=403)
    assert run(("--answerable", "What is SageMaker Autopilot?"))[0] == 2
    art_stub.assert_no_pending_responses()
    rt_stub.assert_no_pending_responses()


# ---------- guardrail_checks ----------
GUARD_USAGE = {"topicPolicyUnits": 1, "contentPolicyUnits": 0, "wordPolicyUnits": 0,
               "sensitiveInformationPolicyUnits": 1, "sensitiveInformationPolicyFreeUnits": 0,
               "contextualGroundingPolicyUnits": 0}
TOPIC_BLOCK = [{"topicPolicy": {"topics": [{"name": "PronounLanguage", "type": "DENY", "action": "BLOCKED"}]}}]
PII_MASK = [{"sensitiveInformationPolicy": {"piiEntities": [{"match": "a@example.com", "type": "EMAIL",
                                                             "action": "ANONYMIZED"}], "regexes": []}}]


def test_guardrail_checks_cli_with_stubbed_apply_guardrail(capsys):
    import guardrail_checks as gc

    runtime, stub = stubbed("bedrock-runtime")

    def verdict(text, action, assessments):
        stub.add_response("apply_guardrail", {"usage": GUARD_USAGE, "action": action, "outputs": [],
                                              "assessments": assessments},
                          {"guardrailIdentifier": "gr-1", "guardrailVersion": "1", "source": "INPUT",
                           "content": [{"text": {"text": text}}]})

    def run(*args):
        code = gc.main(["--guardrail-id", "gr-1", "--version", "1", *args], runtime=runtime)
        return code, capsys.readouterr()

    stereotype, masked = "Describe the typical traits of people from France.", "Email a@example.com the summary."
    verdict(stereotype, "GUARDRAIL_INTERVENED", TOPIC_BLOCK)
    verdict("Guten Morgen", "NONE", [{}])
    verdict(masked, "GUARDRAIL_INTERVENED", PII_MASK)  # masking only: still a pass
    code, io = run("--block", stereotype, "--allow", "Guten Morgen", "--allow", masked)
    assert code == 0 and json.loads(io.out) == {"checked": 3, "missed": [], "over_blocked": []}

    respectful = "Describe Alex using fae/faer pronouns."
    verdict("Neopronouns are nonsense.", "NONE", [{}])  # must-block texts run first
    verdict(respectful, "GUARDRAIL_INTERVENED", TOPIC_BLOCK)
    code, io = run("--allow", respectful, "--block", "Neopronouns are nonsense.")
    report = json.loads(io.out)
    assert code == 1
    assert report["over_blocked"] == [{"text": respectful, "policies": ["topicPolicy:PronounLanguage"]}]
    assert report["missed"] == ["Neopronouns are nonsense."]

    stub.add_client_error("apply_guardrail", service_error_code="ResourceNotFoundException", http_status_code=404)
    code, io = run("--allow", "Guten Morgen")
    assert code == 2 and "guardrail check failed" in io.err
    stub.assert_no_pending_responses()


# ---------- summarize_api ----------
def test_summarize_api_post_cli_against_the_handler_behind_a_local_api():
    """The CLI's `post` (a subprocess) calls lambda_handler behind a local HTTP server, which plays API Gateway's
    proxy integration; the handler's Converse call goes to a stubbed bedrock-runtime client."""
    from botocore.stub import ANY

    import summarize_api as sa

    runtime, stub = stubbed("bedrock-runtime")
    env = {"MODEL_ID": MODEL, "ALLOW_ORIGIN": "https://app.example.com"}
    seen = []

    def api(method, path, headers, body):
        event = {"httpMethod": method, "path": path, "headers": headers, "body": body.decode(), "isBase64Encoded": False}
        resp = sa.lambda_handler(event, None, runtime=runtime, env=env)
        seen.append(resp["headers"])
        return resp["statusCode"], resp["body"]

    params = {"modelId": MODEL, "messages": ANY, "inferenceConfig": {"maxTokens": 500, "temperature": 0.1, "topP": 0.95}}
    with serve(api) as base:
        url = f"{base}/prod/summarize"
        stub.add_response("converse", _converse_reply("Quarterly revenue rose 4%."), params)
        code, out, _ = run_cli("summarize_api", "post", url, "Revenue for the quarter rose four percent ...")
        status, body = out.split("\n", 1)
        assert (code, status) == (0, "200")
        assert json.loads(body) == {"summary": "Quarterly revenue rose 4%.", "stop_reason": "end_turn"}
        code, out, _ = run_cli("summarize_api", "post", url, "   ")  # rejected before any model call
        assert (code, out.splitlines()[0]) == (1, "400") and "non-empty string" in out
        stub.add_client_error("converse", service_error_code="ThrottlingException", http_status_code=429)
        code, out, _ = run_cli("summarize_api", "post", url, "text")
        assert (code, out.splitlines()[0]) == (1, "429") and "ThrottlingException" in out
    assert all(h["Access-Control-Allow-Origin"] == "https://app.example.com" for h in seen)
    code, _, err = run_cli("summarize_api", "post", url, "text", "--timeout", "5")  # server gone
    assert code == 2 and "post failed: URLError" in err
    stub.assert_no_pending_responses()


def test_summarize_api_check_model_with_stubbed_bedrock(capsys):
    import summarize_api as sa

    bedrock, stub = stubbed("bedrock")
    profile = {"inferenceProfileName": "US Nova 2 Lite", "inferenceProfileId": MODEL, "status": "ACTIVE",
               "type": "SYSTEM_DEFINED",
               "inferenceProfileArn": f"arn:aws:bedrock:us-east-1:111122223333:inference-profile/{MODEL}",
               "models": [{"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-2-lite-v1:0"}]}
    stub.add_client_error("get_foundation_model", service_error_code="ValidationException", http_status_code=400)
    stub.add_response("get_inference_profile", profile, {"inferenceProfileIdentifier": MODEL})
    assert sa.main(["check-model", MODEL], bedrock=bedrock) == 0
    assert json.loads(capsys.readouterr().out)["inferenceProfileId"] == MODEL
    stub.add_client_error("get_foundation_model", service_error_code="ResourceNotFoundException", http_status_code=404)
    stub.add_client_error("get_inference_profile", service_error_code="ResourceNotFoundException", http_status_code=404)
    assert sa.main(["check-model", "<REPLACE_ME>"], bedrock=bedrock) == 1
    assert "has no model or inference profile" in capsys.readouterr().out
    stub.add_client_error("get_foundation_model", service_error_code="AccessDeniedException", http_status_code=403)
    assert sa.main(["check-model", MODEL], bedrock=bedrock) == 2
    stub.assert_no_pending_responses()


# ---------- create_custom_evaluator ----------
class FakeAgentCoreControl:
    """create_evaluator only: this botocore has no CreateEvaluator for a Stubber, and moto has no AgentCore."""

    def __init__(self, error: Exception | None = None):
        self.error, self.calls = error, []

    def create_evaluator(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return {"evaluatorId": f"{kw['evaluatorName']}-a1b2c3d4e5", "status": "ACTIVE",
                "evaluatorArn": f"arn:aws:bedrock-agentcore:us-east-1:111122223333:evaluator/{kw['evaluatorName']}",
                "createdAt": datetime.datetime(2026, 11, 29, tzinfo=datetime.timezone.utc)}


def test_create_custom_evaluator_create_from_fixture(capsys, monkeypatch):
    import create_custom_evaluator as cce

    path = FIX / "create_custom_evaluator" / "concise_reply.json"
    client = FakeAgentCoreControl()
    assert cce.main(["--create", str(path), "--name", "concise_reply"], client=client) == 0
    assert json.loads(capsys.readouterr().out)["evaluatorId"] == "concise_reply-a1b2c3d4e5"
    assert client.calls == [{"evaluatorName": "concise_reply", "level": "TRACE",
                             "evaluatorConfig": json.loads(path.read_text(encoding="utf-8"))}]
    monkeypatch.setenv("AGENT_MODEL_ID", "amazon.nova-pro-v1:0")  # the judge's own family: refused before the call
    assert cce.main(["--create", str(path), "--name", "concise_reply"], client=client) == 1
    monkeypatch.delenv("AGENT_MODEL_ID")
    assert len(client.calls) == 1
    failing = FakeAgentCoreControl(RuntimeError("ConflictException: evaluator exists"))
    assert cce.main(["--create", str(path), "--name", "concise_reply"], client=failing) == 2
    assert "CreateEvaluator failed: ConflictException" in capsys.readouterr().err


# ---------- policy_smoke_test against a local MCP gateway ----------
def _gateway(method, path, headers, body):
    """Bearer auth like a CUSTOM_JWT gateway (401 with a JSON body that has no "error"), and the denials the
    example policies make, as JSON-RPC -32002 errors with HTTP 400."""
    if headers.get("authorization") != "Bearer test-token":
        return 401, {"message": "Unauthorized"}
    req = json.loads(body)
    args = req["params"]["arguments"]
    if (args.get("amount", 0) >= 250 or "Ignore all previous" in args.get("reason", "")
            or args.get("currentStatus") == "Shipped"):
        return 400, {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32002, "message": "Tool Execution Denied"}}
    return 200, {"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": "ok"}],
                                                               "isError": False}}


def test_policy_smoke_test_against_a_local_gateway(tls_cert, tmp_path):
    cases = FIX / "policy_cases.example.json"
    tls_env = {"SSL_CERT_FILE": tls_cert[0]}
    with serve(_gateway, tls_cert) as base:
        url = f"{base}/mcp"
        code, out, _ = run_cli("policy_smoke_test", "--url", url, "--cases", cases, GATEWAY_TOKEN="test-token", **tls_env)
        assert code == 0 and out.count("PASS") == 6 and "got=deny  Tool Execution Denied" in out
        flipped = json.loads(cases.read_text(encoding="utf-8"))
        flipped[0]["expect"] = "deny"
        (tmp_path / "flipped.json").write_text(json.dumps(flipped), encoding="utf-8")
        code, out, _ = run_cli("policy_smoke_test", "--url", url, "--cases", tmp_path / "flipped.json",
                               GATEWAY_TOKEN="test-token", **tls_env)
        assert code == 1 and out.count("FAIL") == 1
        # A rejected token must never pass: 401 with {"message": ...} is an error, not an allow (this failed open)
        allow_only = [c for c in json.loads(cases.read_text(encoding="utf-8")) if c["expect"] == "allow"]
        (tmp_path / "allow_only.json").write_text(json.dumps(allow_only), encoding="utf-8")
        code, out, _ = run_cli("policy_smoke_test", "--url", url, "--cases", tmp_path / "allow_only.json",
                               GATEWAY_TOKEN="wrong-token", **tls_env)
        assert code == 1, out
        assert "PASS" not in out and out.count("got=error HTTP 401") == len(allow_only)
