"""Tests for kms_sign_verify.py: fakes for KMS and Lambda, the CLI run as a subprocess on fixture files, and the
AWS paths against moto. AWS is never called. Run: python -m pytest -q test_kms_sign_verify.py"""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed  # noqa: E402

import kms_sign_verify as ksv  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "kms_sign_verify.py"
FIX = HERE / "fixtures" / "kms_sign_verify"
PAYMENT = ('<?xml version="1.0"?>\n<info>\n<customer id="101">\n<name>Doe,Jane</name>\n'
           "<amount>38.95</amount>\n<type>debit</type>\n</customer>\n</info>")
KEYS = {spec: rsa.generate_private_key(public_exponent=65537, key_size=bits)
        for spec, bits in (("RSA_2048", 2048), ("RSA_4096", 4096))}
FRESH = rsa.generate_private_key(public_exponent=65537, key_size=4096)  # what create_key hands out


def public_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


class FakeKMS:
    def __init__(self, alias_error: Exception | None = None, public_key_error: Exception | None = None,
                 salt_length: object = 32) -> None:
        self.keys = {f"key-{spec}": key for spec, key in KEYS.items()}
        self.calls: list[tuple] = []
        self.alias_error, self.public_key_error, self.salt_length = alias_error, public_key_error, salt_length

    def sign(self, KeyId: str, Message: bytes, MessageType: str, SigningAlgorithm: str) -> dict:
        self.calls.append(("sign", MessageType, len(Message), SigningAlgorithm))
        assert len(Message) <= 4096, "real KMS rejects messages over 4,096 bytes"
        algorithm = hashes.SHA256() if MessageType == "RAW" else Prehashed(hashes.SHA256())
        pad = (padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=self.salt_length)
               if SigningAlgorithm == ksv.PSS else padding.PKCS1v15())
        return {"Signature": self.keys[KeyId].sign(Message, pad, algorithm)}

    def create_key(self, KeySpec: str, KeyUsage: str, Description: str) -> dict:
        assert KeyUsage == "SIGN_VERIFY"
        self.keys["new-key"] = FRESH
        self.calls.append(("create_key", KeySpec))
        return {"KeyMetadata": {"KeyId": "new-key"}}

    def create_alias(self, AliasName: str, TargetKeyId: str) -> None:
        if self.alias_error:
            raise self.alias_error
        self.calls.append(("create_alias", AliasName, TargetKeyId))

    def delete_alias(self, AliasName: str) -> None:
        self.calls.append(("delete_alias", AliasName))

    def schedule_key_deletion(self, KeyId: str, PendingWindowInDays: int) -> None:
        self.calls.append(("schedule_key_deletion", KeyId, PendingWindowInDays))

    def get_public_key(self, KeyId: str) -> dict:
        if self.public_key_error:
            raise self.public_key_error
        return {"PublicKey": self.keys[KeyId].public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)}


class FakeLambda:
    def __init__(self, zip_bytes: bytes, variables: dict, config_error: Exception | None = None,
                 code_error: Exception | None = None, code: dict | None = None,
                 aliases: dict | None = None) -> None:
        self.zip_bytes, self.variables = zip_bytes, variables
        self.config_error, self.code_error = config_error, code_error
        self.code = code if code is not None else {"Location": "https://presigned.example/code.zip"}
        self.aliases = aliases or {}
        self.log: list[tuple] = []

    def list_aliases(self, FunctionName: str, **kw) -> dict:
        return {"Aliases": [{"Name": n} for n in self.aliases.get(FunctionName, [])]}

    def get_function(self, FunctionName: str) -> dict:
        return {"Code": self.code}

    def update_function_code(self, FunctionName: str, ZipFile: bytes) -> None:
        if self.code_error:
            raise self.code_error
        self.log.append(("update_code", FunctionName))
        self.zip_bytes = ZipFile

    def get_function_configuration(self, FunctionName: str) -> dict:
        return {"Environment": {"Variables": dict(self.variables)}}

    def update_function_configuration(self, FunctionName: str, Environment: dict) -> None:
        if self.config_error:
            raise self.config_error
        self.log.append(("update_config", FunctionName))
        self.variables = Environment["Variables"]

    def get_waiter(self, name: str):
        assert name == "function_updated_v2"
        log = self.log

        class Waiter:
            def wait(self, FunctionName: str) -> None:
                log.append(("wait", FunctionName))
        return Waiter()


def verifier_zip() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in (("verify.py", b"# verifier code\n"), ("public_key.pem", b"old")):
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    return out.getvalue()


@pytest.mark.parametrize("algorithm", ksv.ALGORITHMS)
def test_round_trip_and_signature_lengths(algorithm: str) -> None:
    kms = FakeKMS()
    for spec, b64_len in (("RSA_2048", 344), ("RSA_4096", 684)):  # 256 and 512 bytes in base64
        signature = ksv.sign_payload(kms, f"key-{spec}", PAYMENT, algorithm)
        assert len(signature) == b64_len
        payload, sig = ksv.unpack(ksv.pack(PAYMENT, signature))
        assert payload == PAYMENT and ksv.verify([public_pem(KEYS[spec])], payload, sig, algorithm)
    assert kms.calls[-1][3] == algorithm


def test_pss_verification_reads_the_salt_length_from_the_signature() -> None:
    # KMS uses a 32-byte salt; a signer with another salt length is still a valid PSS signature
    for salt in (32, padding.PSS.MAX_LENGTH, 0):
        signature = ksv.sign_payload(FakeKMS(salt_length=salt), "key-RSA_2048", PAYMENT)
        assert ksv.verify([public_pem(KEYS["RSA_2048"])], PAYMENT, signature), salt


def test_algorithm_mismatch_fails() -> None:
    signature = ksv.sign_payload(FakeKMS(), "key-RSA_2048", PAYMENT, ksv.PKCS1)
    assert not ksv.verify([public_pem(KEYS["RSA_2048"])], PAYMENT, signature, ksv.PSS)
    with pytest.raises(ValueError):
        ksv.sign_payload(FakeKMS(), "key-RSA_2048", PAYMENT, "RSASSA_PSS_SHA_512")


def test_rejects_tampering_wrong_key_and_garbage() -> None:
    signature = ksv.sign_payload(FakeKMS(), "key-RSA_4096", PAYMENT)
    pem = public_pem(KEYS["RSA_4096"])
    assert not ksv.verify([pem], PAYMENT.replace("38.95", "3895.00"), signature)
    assert not ksv.verify([public_pem(KEYS["RSA_2048"])], PAYMENT, signature)
    for bad in ("not*base64", signature[:-4], signature[:10] + "*" + signature[10:]):
        assert not ksv.verify([pem], PAYMENT, bad)
    with pytest.raises(ValueError):
        ksv.verify([], PAYMENT, signature)


def test_rotation_overlap_accepts_old_and_new() -> None:
    kms = FakeKMS()
    both = [public_pem(KEYS["RSA_2048"]), public_pem(KEYS["RSA_4096"])]
    for key_id in ("key-RSA_2048", "key-RSA_4096"):
        assert ksv.verify(both, PAYMENT, ksv.sign_payload(kms, key_id, PAYMENT))


def test_unpack_is_exact_where_a_pattern_split_breaks() -> None:
    payload = "<payment><fee>.5</fee><amount>10</amount></payment>"
    signature = ksv.sign_payload(FakeKMS(), "key-RSA_2048", payload)
    message = ksv.pack(payload, signature)
    assert ksv.unpack(message) == (payload, signature)
    parts = re.split(r"(>)\.", message)  # splitting on '>.' instead of the last dot
    assert parts[0] + parts[1] != payload
    for bad in ("no-dot-here", "trailing-dot."):
        with pytest.raises(ValueError):
            ksv.unpack(bad)


def test_large_payload_is_signed_as_digest() -> None:
    kms = FakeKMS()
    big = "<batch>" + "<p>x</p>" * 700 + "</batch>"  # over 4,096 bytes
    signature = ksv.sign_payload(kms, "key-RSA_2048", big)
    assert kms.calls[-1][:3] == ("sign", "DIGEST", 32)
    assert ksv.verify([public_pem(KEYS["RSA_2048"])], big, signature)


def test_pkcs1_signature_works_with_python_rsa() -> None:
    pyrsa = pytest.importorskip("rsa")
    signature = ksv.sign_payload(FakeKMS(), "key-RSA_4096", PAYMENT, ksv.PKCS1)
    key = pyrsa.PublicKey.load_pkcs1_openssl_pem(public_pem(KEYS["RSA_4096"]))
    assert pyrsa.verify(PAYMENT.encode(), base64.urlsafe_b64decode(signature), key) == "SHA-256"


def test_der_to_pem_round_trip() -> None:
    pem = ksv.der_to_pem(FakeKMS().get_public_key("key-RSA_4096")["PublicKey"])
    assert all(len(line) <= 64 for line in pem.splitlines())
    assert pem.encode() == public_pem(KEYS["RSA_4096"])


def test_rotate_deploys_verifier_first_and_keeps_other_settings() -> None:
    kms = FakeKMS()
    lam = FakeLambda(verifier_zip(), {"BANK_API_URL": "https://bank.example/v1", "SIGNING_KEY_ID": "old"})
    key_id = ksv.rotate_signing_key(kms, lam, "signer", "verifier", "signing-2", "SIGNING_KEY_ID",
                                    "public_key.pem", fetch=lambda url: lam.zip_bytes)
    assert key_id == "new-key" and ("create_alias", "alias/signing-2", key_id) in kms.calls
    assert lam.variables == {"BANK_API_URL": "https://bank.example/v1", "SIGNING_KEY_ID": key_id}
    assert lam.log == [("update_code", "verifier"), ("wait", "verifier"),
                       ("update_config", "signer"), ("wait", "signer")]
    with zipfile.ZipFile(io.BytesIO(lam.zip_bytes)) as z:
        assert sorted(z.namelist()) == ["public_key.pem", "verify.py"]
        assert z.read("verify.py") == b"# verifier code\n"
        info = z.getinfo("public_key.pem")
        assert info.create_system == 3 and info.external_attr >> 16 == 0o644
        deployed = z.read("public_key.pem")
    signature = ksv.sign_payload(kms, key_id, PAYMENT)
    assert ksv.verify([deployed], PAYMENT, signature)
    assert not ksv.verify([public_pem(KEYS["RSA_4096"])], PAYMENT, signature)


def test_rotate_cleans_up_when_the_alias_fails() -> None:
    kms = FakeKMS(alias_error=RuntimeError("AlreadyExistsException"))
    lam = FakeLambda(verifier_zip(), {"SIGNING_KEY_ID": "old"})
    with pytest.raises(RuntimeError):
        ksv.rotate_signing_key(kms, lam, "s", "v", "taken", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: lam.zip_bytes)
    assert ("schedule_key_deletion", "new-key", 7) in kms.calls
    assert not any(c[0] == "delete_alias" for c in kms.calls)   # the alias belongs to someone else
    assert lam.log == [] and lam.variables == {"SIGNING_KEY_ID": "old"}


@pytest.mark.parametrize("where", ["public_key", "verifier_update"])
def test_rotate_cleans_up_key_and_alias_when_a_later_step_fails(where: str) -> None:
    kms = FakeKMS(public_key_error=RuntimeError("throttled") if where == "public_key" else None)
    lam = FakeLambda(verifier_zip(), {"SIGNING_KEY_ID": "old"},
                     code_error=RuntimeError("CodeStorageExceeded") if where == "verifier_update" else None)
    with pytest.raises(RuntimeError):
        ksv.rotate_signing_key(kms, lam, "s", "v", "signing-2", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: lam.zip_bytes)
    assert ("delete_alias", "alias/signing-2") in kms.calls          # so a rerun can create it again
    assert ("schedule_key_deletion", "new-key", 7) in kms.calls
    assert lam.variables == {"SIGNING_KEY_ID": "old"}


def test_rotate_restores_the_verifier_when_the_signer_update_fails() -> None:
    original = verifier_zip()
    lam = FakeLambda(original, {"SIGNING_KEY_ID": "old"}, config_error=RuntimeError("ResourceConflictException"))
    with pytest.raises(RuntimeError):
        ksv.rotate_signing_key(FakeKMS(), lam, "s", "v", "a", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: original)
    assert lam.zip_bytes == original and lam.variables == {"SIGNING_KEY_ID": "old"}
    assert lam.log == [("update_code", "v"), ("wait", "v"), ("update_code", "v")]


def test_rotate_refuses_image_functions_before_creating_a_key() -> None:
    kms = FakeKMS()
    lam = FakeLambda(b"", {}, code={"ImageUri": "111122223333.dkr.ecr.us-east-1.amazonaws.com/v:1"})
    with pytest.raises(ValueError):
        ksv.rotate_signing_key(kms, lam, "s", "v", "a", "SIGNING_KEY_ID", "public_key.pem")
    assert kms.calls == []


def test_cli_sign_then_verify_is_byte_exact(tmp_path: Path) -> None:
    payload = PAYMENT.replace("Doe,Jane", "Doe,José")  # newlines and non-ASCII
    src, out, pem = tmp_path / "payload.xml", tmp_path / "signed.txt", tmp_path / "public.pem"
    src.write_bytes(payload.encode("utf-8"))
    pem.write_bytes(public_pem(KEYS["RSA_4096"]))
    assert ksv.main(["sign", "--key-id", "key-RSA_4096", "--payload-file", str(src), "--out", str(out)],
                    kms=FakeKMS()) == 0
    assert out.read_bytes().startswith(payload.encode("utf-8") + b".")
    assert ksv.main(["verify", "--pem", str(pem), "--message-file", str(out)]) == 0
    assert ksv.main(["verify", "--pem", str(pem), "--message-file", str(out), "--algorithm", ksv.PKCS1]) == 1


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    signature = ksv.sign_payload(FakeKMS(), "key-RSA_4096", PAYMENT)
    pem, good, bad, nodot, junk = (tmp_path / n for n in ("p.pem", "good.txt", "bad.txt", "nodot.txt", "junk.pem"))
    pem.write_bytes(public_pem(KEYS["RSA_4096"]))
    junk.write_text("not a key")
    good.write_text(ksv.pack(PAYMENT, signature) + "\n", encoding="utf-8", newline="")
    bad.write_text(ksv.pack(PAYMENT + " ", signature), encoding="utf-8", newline="")
    nodot.write_text("no signature here", encoding="utf-8")
    verify = ["verify", "--pem", str(pem), "--message-file"]
    assert ksv.main(verify + [str(good)]) == 0
    assert ksv.main(verify + [str(bad)]) == 1
    assert ksv.main(verify + [str(nodot)]) == 2                        # unparsable input, not a failed check
    assert ksv.main(verify + [str(tmp_path / "missing.txt")]) == 2
    assert ksv.main(["verify", "--pem", str(junk), "--message-file", str(good)]) == 2
    rotate = ["rotate", "--signer", "s", "--verifier", "v", "--alias", "a", "--env-var", "K", "--pem-name", "p.pem"]
    assert ksv.main(rotate, kms=FakeKMS(), lam=FakeLambda(b"", {}, code={})) == 2   # AWS-side problem
    with pytest.raises(SystemExit) as e:
        ksv.main(["rotate", "--signer", "s", "--verifier", "v", "--alias", "a"])  # env var and PEM name required
    assert e.value.code == 2
    assert "rotate failed" in capsys.readouterr().err


# ---------------------------------------------------------------- the CLI as a subprocess, on fixture files

BLOCKED_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
BLOCKED_ENV.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                   AWS_EC2_METADATA_DISABLED="true", PYTHONDONTWRITEBYTECODE="1")


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=BLOCKED_ENV, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.parametrize("message,code,text", [
    ("signed_ok.txt", 0, "OK: signature verified"),
    ("signed_tampered.txt", 1, "FAILED: signature not verified"),
    ("signed_malformed.txt", 2, "verify failed: ValueError"),
])
def test_e2e_verify_fixture(message: str, code: int, text: str) -> None:
    r = run_cli("verify", "--pem", str(FIX / "public_key.pem"), "--message-file", str(FIX / message))
    assert r.returncode == code, r.stderr
    assert text in r.stdout + r.stderr


def test_e2e_sign_without_credentials_is_exit_2(tmp_path: Path) -> None:
    payload = tmp_path / "p.txt"
    payload.write_text("hello", encoding="utf-8")
    r = run_cli("sign", "--key-id", "alias/example", "--payload-file", str(payload))
    assert r.returncode == 2 and "sign failed" in r.stderr


# ---------------------------------------------------------------- moto

@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch):
    moto = pytest.importorskip("moto")
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        import boto3
        yield boto3


@pytest.mark.parametrize("algorithm", ksv.ALGORITHMS)
def test_moto_sign_cli_then_offline_verify(aws, tmp_path: Path, algorithm: str) -> None:
    kms = aws.client("kms")
    key_id = kms.create_key(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY")["KeyMetadata"]["KeyId"]
    kms.create_alias(AliasName="alias/example-signing", TargetKeyId=key_id)
    src, out, pem = tmp_path / "payload.xml", tmp_path / "signed.txt", tmp_path / "public.pem"
    src.write_text(PAYMENT, encoding="utf-8", newline="")
    pem.write_text(ksv.der_to_pem(kms.get_public_key(KeyId=key_id)["PublicKey"]), encoding="ascii")
    assert ksv.main(["sign", "--key-id", "alias/example-signing", "--payload-file", str(src), "--out", str(out),
                     "--algorithm", algorithm]) == 0                       # boto3 client built by the script
    assert ksv.main(["verify", "--pem", str(pem), "--message-file", str(out), "--algorithm", algorithm]) == 0


def test_moto_digest_signing_is_accepted_by_kms_verify(aws) -> None:
    # moto hashes DIGEST messages again, so its DIGEST signatures don't verify offline; check the call shape only
    kms = aws.client("kms")
    key_id = kms.create_key(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY")["KeyMetadata"]["KeyId"]
    big = "x" * 5000
    signature = base64.urlsafe_b64decode(ksv.sign_payload(kms, key_id, big, ksv.PKCS1))
    assert kms.verify(KeyId=key_id, Message=hashlib.sha256(big.encode()).digest(), MessageType="DIGEST",
                      Signature=signature, SigningAlgorithm=ksv.PKCS1)["SignatureValid"]


def _moto_functions(aws, verifier_code: bytes) -> object:
    role = aws.client("iam").create_role(RoleName="example-fn-role", AssumeRolePolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                "Action": "sts:AssumeRole"}]}))["Role"]["Arn"]
    lam = aws.client("lambda")
    for name, env in (("verifier-fn", {}), ("signer-fn", {"BANK_API_URL": "https://bank.example/v1",
                                                          "SIGNING_KEY_ID": "old"})):
        lam.create_function(FunctionName=name, Runtime="python3.12", Role=role, Handler="verify.handler",
                            Code={"ZipFile": verifier_code}, Environment={"Variables": env})
    return lam


def test_moto_rotate_end_to_end(aws) -> None:
    original = verifier_zip()
    lam = _moto_functions(aws, original)
    kms = aws.client("kms")
    before = lam.get_function(FunctionName="verifier-fn")["Configuration"]["CodeSha256"]
    key_id = ksv.rotate_signing_key(kms, lam, "signer-fn", "verifier-fn", "example-signing-2", "SIGNING_KEY_ID",
                                    "public_key.pem", key_spec="RSA_2048", fetch=lambda url: original)
    variables = lam.get_function_configuration(FunctionName="signer-fn")["Environment"]["Variables"]
    assert variables == {"BANK_API_URL": "https://bank.example/v1", "SIGNING_KEY_ID": key_id}
    assert lam.get_function(FunctionName="verifier-fn")["Configuration"]["CodeSha256"] != before
    aliases = {a["AliasName"]: a.get("TargetKeyId") for a in kms.list_aliases()["Aliases"]}
    assert aliases["alias/example-signing-2"] == key_id
    pem = ksv.der_to_pem(kms.get_public_key(KeyId=key_id)["PublicKey"]).encode()
    assert ksv.verify([pem], PAYMENT, ksv.sign_payload(kms, "alias/example-signing-2", PAYMENT, ksv.PKCS1), ksv.PKCS1)


def test_moto_rotate_refuses_a_function_with_an_alias(aws) -> None:
    lam = _moto_functions(aws, verifier_zip())
    version = lam.publish_version(FunctionName="signer-fn")["Version"]
    lam.create_alias(FunctionName="signer-fn", Name="live", FunctionVersion=version)
    kms = aws.client("kms")
    with pytest.raises(ValueError, match="signer-fn has aliases"):
        ksv.rotate_signing_key(kms, lam, "signer-fn", "verifier-fn", "a", "SIGNING_KEY_ID", "public_key.pem",
                               key_spec="RSA_2048", fetch=lambda url: verifier_zip())
    assert kms.list_keys()["Keys"] == []


def test_moto_rotate_with_a_taken_alias_schedules_the_new_key_for_deletion(aws) -> None:
    original = verifier_zip()
    lam = _moto_functions(aws, original)
    kms = aws.client("kms")
    other = kms.create_key(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY")["KeyMetadata"]["KeyId"]
    kms.create_alias(AliasName="alias/taken", TargetKeyId=other)
    with pytest.raises(Exception, match="AlreadyExists"):
        ksv.rotate_signing_key(kms, lam, "signer-fn", "verifier-fn", "taken", "SIGNING_KEY_ID", "public_key.pem",
                               key_spec="RSA_2048", fetch=lambda url: original)
    states = {k["KeyId"]: kms.describe_key(KeyId=k["KeyId"])["KeyMetadata"]["KeyState"] for k in kms.list_keys()["Keys"]}
    assert states.pop(other) == "Enabled" and list(states.values()) == ["PendingDeletion"]
    aliases = {a["AliasName"]: a.get("TargetKeyId") for a in kms.list_aliases()["Aliases"]}
    assert aliases["alias/taken"] == other                                 # the existing alias is untouched
    assert lam.get_function_configuration(FunctionName="signer-fn")["Environment"]["Variables"]["SIGNING_KEY_ID"] == "old"


def test_rotate_restores_the_verifier_when_its_update_never_settles() -> None:
    original = verifier_zip()
    lam = FakeLambda(original, {"SIGNING_KEY_ID": "old"})
    kms = FakeKMS()

    class FailingWaiter:
        def wait(self, FunctionName: str) -> None:
            raise RuntimeError("Waiter FunctionUpdatedV2 failed: LastUpdateStatus Failed")
    lam.get_waiter = lambda name: FailingWaiter()
    with pytest.raises(RuntimeError, match="Waiter"):
        ksv.rotate_signing_key(kms, lam, "s", "v", "signing-2", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: original)
    assert lam.zip_bytes == original and lam.log == [("update_code", "v"), ("update_code", "v")]
    assert ("delete_alias", "alias/signing-2") in kms.calls and ("schedule_key_deletion", "new-key", 7) in kms.calls
    assert lam.variables == {"SIGNING_KEY_ID": "old"}


def test_rotate_refuses_a_package_that_is_not_a_zip_before_creating_a_key() -> None:
    kms = FakeKMS()
    with pytest.raises(ValueError, match="not a .zip"):
        ksv.rotate_signing_key(kms, FakeLambda(b"", {}), "s", "v", "a", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: b"<html>expired presigned URL</html>")
    assert kms.calls == []


def test_rotate_accepts_an_alias_with_or_without_its_prefix() -> None:
    kms = FakeKMS()
    lam = FakeLambda(verifier_zip(), {})
    ksv.rotate_signing_key(kms, lam, "s", "v", "alias/signing-2", "K", "public_key.pem", fetch=lambda url: lam.zip_bytes)
    assert ("create_alias", "alias/signing-2", "new-key") in kms.calls


def test_rotate_still_cleans_up_the_key_when_the_restore_fails_too() -> None:
    original = verifier_zip()
    lam = FakeLambda(original, {"SIGNING_KEY_ID": "old"})
    kms = FakeKMS()
    calls = []

    def update(FunctionName: str, ZipFile: bytes) -> None:
        calls.append(FunctionName)
        if len(calls) > 1:
            raise RuntimeError("TooManyRequestsException")

    class FailingWaiter:
        def wait(self, FunctionName: str) -> None:
            raise RuntimeError("Waiter FunctionUpdatedV2 failed")
    lam.update_function_code, lam.get_waiter = update, (lambda name: FailingWaiter())
    with pytest.raises(RuntimeError, match="check it by hand"):
        ksv.rotate_signing_key(kms, lam, "s", "v", "signing-2", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: original)
    assert calls == ["v", "v"] and ("schedule_key_deletion", "new-key", 7) in kms.calls



class FlakyWaiterLambda(FakeLambda):
    """The signer's update call returns, but its wait fails; optionally the rollback call fails too."""

    def __init__(self, *a, rollback_fails: bool = False, **kw) -> None:
        super().__init__(*a, **kw)
        self.rollback_fails, self.config_calls = rollback_fails, 0

    def update_function_configuration(self, FunctionName: str, Environment: dict) -> None:
        self.config_calls += 1
        if self.rollback_fails and self.config_calls > 1:
            raise RuntimeError("ResourceConflictException")
        super().update_function_configuration(FunctionName, Environment)

    def get_waiter(self, name: str):
        log = self.log

        class Waiter:
            def wait(self, FunctionName: str) -> None:
                log.append(("wait", FunctionName))
                if FunctionName == "s" and sum(1 for e in log if e == ("wait", "s")) == 1:
                    raise RuntimeError("Waiter FunctionUpdatedV2 failed: Max attempts exceeded")
        return Waiter()


def test_rotate_rolls_back_both_functions_when_the_signer_wait_fails() -> None:
    original, kms = verifier_zip(), FakeKMS()
    lam = FlakyWaiterLambda(original, {"API_URL": "https://bank.example", "SIGNING_KEY_ID": "old"})
    with pytest.raises(RuntimeError, match="Max attempts"):
        ksv.rotate_signing_key(kms, lam, "s", "v", "signing-2", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: original)
    assert lam.variables == {"API_URL": "https://bank.example", "SIGNING_KEY_ID": "old"}
    assert lam.zip_bytes == original
    assert ("schedule_key_deletion", "new-key", 7) in kms.calls and ("delete_alias", "alias/signing-2") in kms.calls


def test_rotate_keeps_the_key_when_the_signer_cannot_be_put_back() -> None:
    original, kms = verifier_zip(), FakeKMS()
    lam = FlakyWaiterLambda(original, {"SIGNING_KEY_ID": "old"}, rollback_fails=True)
    with pytest.raises(RuntimeError, match="may sign with new-key"):
        ksv.rotate_signing_key(kms, lam, "s", "v", "signing-2", "SIGNING_KEY_ID", "public_key.pem",
                               fetch=lambda url: original)
    assert lam.variables["SIGNING_KEY_ID"] == "new-key" and lam.zip_bytes != original
    assert not any(c[0] in ("schedule_key_deletion", "delete_alias") for c in kms.calls)


def test_rotate_refuses_a_pem_name_the_package_does_not_have() -> None:
    kms = FakeKMS()
    with pytest.raises(ValueError, match="pubkey.pem is not in the code package"):
        ksv.rotate_signing_key(kms, FakeLambda(verifier_zip(), {}), "s", "v", "a", "K", "pubkey.pem",
                               fetch=lambda url: verifier_zip())
    assert kms.calls == []


def test_rotate_refuses_functions_with_aliases() -> None:
    kms = FakeKMS()
    lam = FakeLambda(verifier_zip(), {}, aliases={"s": ["live"]})
    with pytest.raises(ValueError, match=r"s has aliases \(live\)"):
        ksv.rotate_signing_key(kms, lam, "s", "v", "a", "K", "public_key.pem", fetch=lambda url: verifier_zip())
    assert kms.calls == [] and lam.log == []



def test_moto_cli_rotate_notes_published_versions(aws, monkeypatch, capsys) -> None:
    lam = _moto_functions(aws, verifier_zip())
    lam.publish_version(FunctionName="signer-fn")
    monkeypatch.setattr(ksv, "_download", lambda url: verifier_zip())       # moto can't serve the code location
    monkeypatch.setattr(ksv.rotate_signing_key, "__defaults__", ("RSA_2048", lambda url: verifier_zip()))
    assert ksv.main(["rotate", "--signer", "signer-fn", "--verifier", "verifier-fn", "--alias", "example-signing-3",
                     "--env-var", "SIGNING_KEY_ID", "--pem-name", "public_key.pem"]) == 0
    err = capsys.readouterr().err
    assert "published versions 1 of signer-fn still hold the old code" in err and "verifier-fn" not in err
