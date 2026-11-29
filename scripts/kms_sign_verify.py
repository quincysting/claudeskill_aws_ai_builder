"""Sign messages with an AWS KMS asymmetric RSA key, verify them offline with the public key, and rotate the
key that a signer and a verifier Lambda function use.

The private key never leaves KMS. The verifier needs only the public key (GetPublicKey returns DER
SubjectPublicKeyInfo), so another organisation can verify without access to your account. The wire format is
the payload, a dot, then the base64url signature. base64url has no '.', so splitting on the last dot is exact.

- `sign_payload`: KMS Sign over the UTF-8 payload. A payload over 4,096 bytes is hashed locally and sent as
  MessageType DIGEST, which gives the same signature as RAW would.
- `verify`: offline check against one or more PEM public keys. Pass the old and the new key during a rotation.
- `pack` / `unpack`, `der_to_pem`, `replace_file_in_zip` (keeps the other files and sets mode 0644, so Lambda's
  non-root user can read the new one).
- `rotate_signing_key`: create a SIGN_VERIFY key and its alias, deploy the public key into the verifier's code
  package, then point the signer's environment variable at the new key, merging the other variables. It refuses
  functions with aliases and a PEM name that isn't in the package. Any failure puts the signer's variables and
  the verifier's package back, removes the new alias and schedules the new key for deletion.
- CLI: `sign`, `verify`, `rotate`.

Algorithms: RSASSA_PSS_SHA_256 (the default; KMS prefers PSS for RSA keys) or RSASSA_PKCS1_V1_5_SHA_256 for
verifiers that only do PKCS #1 v1.5 (python-rsa, for example). Signer and verifier must use the same one. KMS
signs PSS with a 256-bit salt; verification accepts any salt length, which PSS allows.

Python 3.10+. `verify` needs `cryptography`. `sign` and `rotate` need boto3 and credentials.
Exit codes: 0 verified or done, 1 signature not verified, 2 bad arguments, unreadable input or a failed AWS call.
Test: python -m pytest -q test_kms_sign_verify.py

    python kms_sign_verify.py sign --key-id alias/payment-signing --payload-file payment.xml --out signed.txt
    python kms_sign_verify.py verify --pem old.pem --pem new.pem --message-file signed.txt
    python kms_sign_verify.py rotate --signer signer-fn --verifier verifier-fn --alias payment-signing-2 \\
        --env-var SIGNING_KEY_ID --pem-name public_key.pem
"""

import argparse
import base64
import hashlib
import io
import re
import sys
import textwrap
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from typing import Any

PSS = "RSASSA_PSS_SHA_256"
PKCS1 = "RSASSA_PKCS1_V1_5_SHA_256"
ALGORITHMS = (PSS, PKCS1)
KMS_RAW_LIMIT = 4096  # bytes: KMS Sign takes at most 4,096 bytes; larger messages go as a digest


def der_to_pem(der: bytes) -> str:
    """GetPublicKey returns DER (SubjectPublicKeyInfo). Most verifiers want PEM."""
    body = "\n".join(textwrap.wrap(base64.b64encode(der).decode("ascii"), 64))
    return f"-----BEGIN PUBLIC KEY-----\n{body}\n-----END PUBLIC KEY-----\n"


def sign_payload(kms: Any, key_id: str, payload: str, algorithm: str = PSS) -> str:
    """The base64url signature that KMS makes over the UTF-8 payload."""
    if algorithm not in ALGORITHMS:
        raise ValueError(f"algorithm must be one of {ALGORITHMS}")
    data = payload.encode("utf-8")
    if len(data) > KMS_RAW_LIMIT:
        message = {"Message": hashlib.sha256(data).digest(), "MessageType": "DIGEST"}
    else:
        message = {"Message": data, "MessageType": "RAW"}
    response = kms.sign(KeyId=key_id, SigningAlgorithm=algorithm, **message)
    return base64.urlsafe_b64encode(response["Signature"]).decode("ascii")


def pack(payload: str, signature: str) -> str:
    return f"{payload}.{signature}"


def unpack(message: str) -> tuple[str, str]:
    """Split on the last dot. Splitting on a pattern such as '>.' breaks on a payload like '<fee>.5</fee>'."""
    payload, sep, signature = message.rpartition(".")
    if not sep or not signature:
        raise ValueError("message has no '.<signature>' suffix")
    return payload, signature


def _padding(algorithm: str) -> Any:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    if algorithm == PSS:  # KMS signs with SHA-256 for the digest and MGF1 and a 256-bit salt
        # AUTO (cryptography 37+) reads the salt length from the signature, as RFC 8017 verification allows
        return padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=getattr(padding.PSS, "AUTO", 32))
    if algorithm == PKCS1:
        return padding.PKCS1v15()
    raise ValueError(f"algorithm must be one of {ALGORITHMS}")


def verify(public_pems: Iterable[bytes], payload: str, signature: str, algorithm: str = PSS) -> bool:
    """True if any of the keys verifies the signature. Raises ValueError or TypeError for unusable keys."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pad = _padding(algorithm)
    # urlsafe_b64decode silently drops characters outside the alphabet, so check it first
    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", signature):
        return False
    try:
        raw = base64.urlsafe_b64decode(signature)
    except ValueError:  # bad padding (binascii.Error is a ValueError)
        return False
    keys = [serialization.load_pem_public_key(pem) for pem in public_pems]
    if not keys:
        raise ValueError("no public keys given")
    for key in keys:
        if not isinstance(key, rsa.RSAPublicKey):
            raise TypeError("only RSA public keys are supported")
        try:
            key.verify(raw, payload.encode("utf-8"), pad, hashes.SHA256())
            return True
        except InvalidSignature:
            continue
    return False


def replace_file_in_zip(zip_bytes: bytes, name: str, content: bytes) -> bytes:
    """A copy of the archive with `name` added or replaced. The other files are kept."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename != name:
                dst.writestr(item, src.read(item))
        new = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
        # writestr's default mode is 0600, which Lambda's non-root user can't read. The mode bits only count
        # when create_system is 3 (Unix); on Windows the default is 0.
        new.create_system = 3
        new.external_attr = 0o644 << 16
        dst.writestr(new, content, zipfile.ZIP_DEFLATED)
    return out.getvalue()


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:  # presigned URL from GetFunction
        return response.read()


def published_versions(lam: Any, function: str) -> list[str]:
    """Published versions of a function. They keep their own code and variables, so rotation can't reach callers
    that invoke one directly."""
    found, marker = [], None
    while True:
        page = lam.list_versions_by_function(FunctionName=function, **({"Marker": marker} if marker else {}))
        found += [v["Version"] for v in page.get("Versions", []) if v.get("Version") != "$LATEST"]
        marker = page.get("NextMarker")
        if not marker:
            return found


def _aliases(lam: Any, function: str) -> list[str]:
    names, marker = [], None
    while True:
        page = lam.list_aliases(FunctionName=function, **({"Marker": marker} if marker else {}))
        names += [a.get("Name", "?") for a in page.get("Aliases", [])]
        marker = page.get("NextMarker")
        if not marker:
            return names


def rotate_signing_key(kms: Any, lam: Any, signer: str, verifier: str, alias: str, env_var: str, pem_name: str,
                       key_spec: str = "RSA_4096", fetch: Callable[[str], bytes] = _download) -> str:
    """Create a key, deploy its public key to the verifier, then switch the signer. Returns the new key ID.

    Updates $LATEST only, so it refuses functions with aliases (callers of an alias would keep the old code or
    key). It can't see callers that invoke a published version by ARN; the CLI lists those versions in a note. Any failure puts both functions back and removes the new key; if the signer can't be put back, the key
    is left enabled and the error says so, because a signer that already uses it would fail on a disabled key.
    The old key stays enabled. Disabling or deleting it doesn't stop offline verification with its public key:
    retire it by removing its PEM from every verifier."""
    # ponytail: the verifier holds one PEM, so requests signed with the old key in flight fail for the seconds
    # between the two updates. Ship both PEMs and call verify() with both to close that window.
    for function in (verifier, signer):
        if names := _aliases(lam, function):
            raise ValueError(f"{function} has aliases ({', '.join(names)}); this updates $LATEST only, so publish a "
                             "version and move the alias with your deployment tool instead")
    location = lam.get_function(FunctionName=verifier).get("Code", {}).get("Location")
    if not location:
        raise ValueError(f"{verifier} has no .zip code location (container image functions aren't supported)")
    original = fetch(location)
    if not zipfile.is_zipfile(io.BytesIO(original)):
        raise ValueError(f"the code package of {verifier} is not a .zip file")
    with zipfile.ZipFile(io.BytesIO(original)) as z:
        if pem_name not in z.namelist():  # a typo would add a file the verifier never reads
            raise ValueError(f"{pem_name} is not in the code package of {verifier} ({', '.join(z.namelist()[:10])})")
    variables = (lam.get_function_configuration(FunctionName=signer).get("Environment") or {}).get("Variables") or {}
    alias = alias.removeprefix("alias/")
    waiter = lam.get_waiter("function_updated_v2")

    key_id = kms.create_key(KeySpec=key_spec, KeyUsage="SIGN_VERIFY",
                            Description=f"message signing {key_spec}")["KeyMetadata"]["KeyId"]
    alias_made = code_sent = signer_sent = False
    try:
        kms.create_alias(AliasName=f"alias/{alias}", TargetKeyId=key_id)
        alias_made = True
        pem = der_to_pem(kms.get_public_key(KeyId=key_id)["PublicKey"]).encode("ascii")
        package = replace_file_in_zip(original, pem_name, pem)
        # Verifier first, so it can check new signatures before any are sent.
        lam.update_function_code(FunctionName=verifier, ZipFile=package)
        code_sent = True
        waiter.wait(FunctionName=verifier)
        # UpdateFunctionConfiguration replaces every variable, so merge into the current set
        lam.update_function_configuration(FunctionName=signer,
                                          Environment={"Variables": {**variables, env_var: key_id}})
        signer_sent = True
        waiter.wait(FunctionName=signer)
    except Exception as exc:
        if signer_sent:  # the signer may already sign with the new key: put its old variables back first
            try:
                lam.update_function_configuration(FunctionName=signer, Environment={"Variables": variables})
                waiter.wait(FunctionName=signer)
            except Exception as e:
                raise RuntimeError(f"{type(exc).__name__}: {exc}; putting the old variables back on {signer} also "
                                   f"failed ({type(e).__name__}: {e}). {signer} may sign with {key_id}, so that key "
                                   f"and the new package on {verifier} were left in place: check both by hand") from exc
        restore_error = None
        if code_sent:
            try:
                lam.update_function_code(FunctionName=verifier, ZipFile=original)
            except Exception as e:  # still remove the unused key, then report both
                restore_error = e
        if alias_made:
            kms.delete_alias(AliasName=f"alias/{alias}")
        kms.schedule_key_deletion(KeyId=key_id, PendingWindowInDays=7)  # nothing signs with it now
        if restore_error is not None:
            raise RuntimeError(f"{type(exc).__name__}: {exc}; putting the old package back on {verifier} also "
                               f"failed ({type(restore_error).__name__}: {restore_error}), so check it by hand") from exc
        raise
    return key_id


def _read(path: str) -> str:
    with open(path, encoding="utf-8", newline="") as f:  # keep the bytes exactly as signed
        return f.read()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sign with a KMS asymmetric key, verify offline, rotate the key.")
    commands = parser.add_subparsers(dest="command", required=True)
    sign = commands.add_parser("sign", help="sign a payload file with a KMS key")
    sign.add_argument("--key-id", required=True, help="key ID, key ARN or alias/<name>")
    sign.add_argument("--payload-file", required=True)
    sign.add_argument("--out", help="write the signed message here, byte for byte. Use it on Windows, where "
                                    "shell redirection changes newlines and encoding")
    check = commands.add_parser("verify", help="verify a signed message offline")
    check.add_argument("--pem", action="append", required=True, help="public key PEM, repeatable")
    check.add_argument("--message-file", required=True)
    for p in (sign, check):
        p.add_argument("--algorithm", choices=ALGORITHMS, default=PSS)
    rotate = commands.add_parser("rotate", help="rotate the signing key of a signer and verifier Lambda pair")
    rotate.add_argument("--signer", required=True, help="signer Lambda function name")
    rotate.add_argument("--verifier", required=True, help="verifier Lambda function name (.zip package)")
    rotate.add_argument("--alias", required=True, help="alias for the new key, without alias/")
    rotate.add_argument("--env-var", required=True, help="signer environment variable that holds the key ID")
    rotate.add_argument("--pem-name", required=True, help="public key file name inside the verifier package")
    rotate.add_argument("--key-spec", default="RSA_4096", choices=["RSA_2048", "RSA_3072", "RSA_4096"])
    return parser


def _run(args: argparse.Namespace, kms: Any, lam: Any) -> int:
    if args.command == "verify":
        payload, signature = unpack(_read(args.message_file).rstrip("\r\n"))
        pems = []
        for path in args.pem:
            with open(path, "rb") as f:
                pems.append(f.read())
        ok = verify(pems, payload, signature, args.algorithm)
        print("OK: signature verified" if ok else "FAILED: signature not verified")
        return 0 if ok else 1
    if kms is None:
        import boto3  # only the commands that call AWS need it

        kms = boto3.client("kms")
        lam = lam or boto3.client("lambda")
    if args.command == "sign":
        payload = _read(args.payload_file)
        signed = (pack(payload, sign_payload(kms, args.key_id, payload, args.algorithm)) + "\n").encode("utf-8")
        if args.out:
            with open(args.out, "wb") as f:
                f.write(signed)
        else:
            sys.stdout.flush()
            sys.stdout.buffer.write(signed)  # bypass text-mode newline and code-page translation
        return 0
    key_id = rotate_signing_key(kms, lam, args.signer, args.verifier, args.alias, args.env_var, args.pem_name,
                                args.key_spec)
    print(f"new signing key {key_id} is live on $LATEST of {args.verifier} and {args.signer}; the old key is "
          "still enabled")
    for function in (args.verifier, args.signer):
        if versions := published_versions(lam, function):
            print(f"note: published versions {', '.join(versions)} of {function} still hold the old code and "
                  "variables; anything that invokes them by version ARN keeps the old key", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None, kms: Any = None, lam: Any = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args, kms, lam)
    except Exception as e:  # OSError, ValueError (bad message or key), ImportError, botocore errors, ...
        print(f"{args.command} failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
