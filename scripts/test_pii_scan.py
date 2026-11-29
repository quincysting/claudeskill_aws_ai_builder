"""Tests for pii_scan.py with synthetic values only (public test card numbers): unit tests, the CLI as a subprocess on
fixture files, and audit-glue on API output produced by moto. AWS is never called.
Run: python -m pytest -q test_pii_scan.py"""
import csv
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

import pii_scan as p

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "pii_scan.py"
FIX = HERE / "fixtures" / "pii_scan"

HEADER = ["uid", "name", "ssn", "job", "company", "personal_email", "city",
          "card_provider", "approved_date", "approved_card_type", "spending_limit"]
SSN_ONLY = {"USA_SSN": [{"action": "REDACT", "actionOptions": {"redactText": "###-##-####"}}]}
KEY = "arn:aws:kms:us-east-1:111122223333:key/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def row(ssn="123-45-6789", email="test.user@example.com", name="Test Person"):
    return ["12345", name, ssn, "Tester", "Example Co", email, "Springfield",
            "VISA 16 digit", "01/02/2020", "gold_card", "50000"]


def test_detectors():
    assert p.detect("123-45-6789") == {"USA_SSN"}
    for bad in ("000-12-3456", "666-12-3456", "912-34-5678", "123-00-4567", "123-45-0000", "###-##-####"):
        assert "USA_SSN" not in p.detect(bad), bad
    assert p.detect("123456789") == set() and p.detect("123456789", {"USA_SSN"}) == {"USA_SSN"}
    assert "EMAIL" in p.detect("mail a.b+c@mail.example.org")
    assert "CREDIT_CARD" in p.detect("4111 1111 1111 1111") and "CREDIT_CARD" in p.detect("4111111111111111 123")
    assert "CREDIT_CARD" not in p.detect("4111 1111 1111 1112") and "CREDIT_CARD" not in p.detect("0000000000000")
    assert "CREDIT_CARD" in p.detect("3782 822463 10005") and "CREDIT_CARD" in p.detect("4111  1111 1111 1111")
    assert "PHONE_NUMBER" in p.detect("(212) 555-0187") and "PHONE_NUMBER" in p.detect("+1 212-555-0187")
    assert "PHONE_NUMBER" not in p.detect("9876543210") and "PHONE_NUMBER" in p.detect("2125550187", {"PHONE_NUMBER"})
    assert "IP_ADDRESS" in p.detect("10.1.2.3") and "IP_ADDRESS" not in p.detect("999.1.2.3")
    for benign in ("50000", "01/02/2020", "2020-01-02", "1705312200000"):
        assert p.detect(benign) == set(), benign
    assert "USA_SSN" in p.detect("SSN-123-45-6789") and "USA_SSN" not in p.detect("1-123-45-6789-01")
    assert "PHONE_NUMBER" in p.detect("Tel-212-555-0187") and "PHONE_NUMBER" in p.detect("+12125550187")
    rnd = random.Random(7)  # space-joined numeric ids must not slide into a Luhn-valid "card"
    ids = [" ".join(str(rnd.randint(10000, 99999)) for _ in range(rnd.randint(3, 6))) for _ in range(300)]
    assert sum("CREDIT_CARD" in p.detect(v) for v in ids) == 0
    ts = next(str(1705312200000 + i) for i in range(10) if p.luhn_ok(str(1705312200000 + i)))
    assert "CREDIT_CARD" not in p.detect(ts)  # Luhn-valid epoch milliseconds start with 1


def test_header_hints():
    h = p.header_hints(["name", "firstName", "lname", "company_name", "file_name", "date_of_birth", "birthdate",
                        "home address", "email_address", "ip_address", "zipcode", "ssn", "mobile_phone", "username"])
    assert h["name"] == h["firstName"] == h["lname"] == {"PERSON_NAME"}
    assert not {"company_name", "file_name", "username", "email_address", "ip_address"} & set(h)
    assert h["date_of_birth"] == h["birthdate"] == {"DATE_OF_BIRTH"}
    assert h["home address"] == h["zipcode"] == {"ADDRESS"}
    assert h["ssn"] == {"USA_SSN"} and h["mobile_phone"] == {"PHONE_NUMBER"}
    assert p.header_hints(["social_media", "mobile_app", "cell_type", "street_name", "address_type"]) == {
        "street_name": {"ADDRESS"}}
    h = p.header_hints(["address1", "address_line_1", "addr1", "Address Line 2", "streetAddress"])
    assert len(h) == 5 and all(v == {"ADDRESS"} for v in h.values())


def test_raw_mode_reports_config_gaps():
    msgs = p.leaks(p.scan(HEADER, [row(), row(ssn="234-56-7890", email="x.y@example.net")]), "raw", SSN_ONLY)
    assert any(m.startswith("EMAIL in personal_email is not in the masking config") for m in msgs)
    assert any(m.startswith("PERSON_NAME in name") for m in msgs)
    assert not any(m.startswith("USA_SSN") for m in msgs)
    res = p.scan(["dob", "ssn"], [["01/02/1980", "123-45-6789"]])
    assert any("DATE_OF_BIRTH in dob has no Glue managed type" in m for m in p.leaks(res, "raw", SSN_ONLY))
    assert p.leaks(res, "raw", SSN_ONLY, allow=["dob"]) == []


def test_masked_mode_ignores_what_the_job_claims():
    res = p.scan(["ssn", "notes"], [["###-##-####", "call 123-45-6789"]], {"ssn": "###-##-####"})
    assert any(m.startswith("USA_SSN in notes is still present") for m in p.leaks(res, "masked", SSN_ONLY))
    res = p.scan(["ssn", "name"], [["###-##-####", "REDACTED"], [None, ""]], {"ssn": "###-##-####", "name": "REDACTED"})
    assert p.leaks(res, "masked") == []
    res = p.scan(["ssn"], [["###-##-####"], ["345-67-8901"]], {"ssn": "###-##-####"})
    assert "ssn: 1 of 2 values are neither null nor the redaction text" in p.leaks(res, "masked")
    with pytest.raises(ValueError, match="SSN"):  # a typo must not silently skip the check
        p.scan(["ssn"], [["123-45-6789"]], {"SSN": "###-##-####"})


def test_scrub_values():
    out, s, n = p.scrub_value("card 4111 1111 1111 1111, order 12345, phone 555-0100")
    assert out == "card **** **** **** 1111, order 12345, phone 555-0100" and (s, n) == (0, 1)
    assert p.scrub_value("5500-0000-0000-0004")[0] == "****-****-****-0004"
    assert p.scrub_value("id 99 4111111111111111") == ("id ** ************1111", 0, 1)  # card inside a longer run
    assert p.scrub_value("card_4111111111111111")[0] == "card_************1111"
    assert p.scrub_value("id_123-45-6789")[0] == "id_XXX-XX-XXXX"
    out = p.scrub_value("ts 2024-11-17 4111111111111111")[0]
    assert out.endswith("************1111") and not any(ch.isdigit() for ch in out[:-4])
    assert p.scrub_value("ssn-123-45-6789 / 123-45-6789-") == ("ssn-XXX-XX-XXXX / XXX-XX-XXXX-", 2, 0)
    assert p.scrub_value("ref 1234-123-45-6789")[1] == 0
    out, s, n = p.scrub_value("ssn 123-45-6789 / bad 000-12-3456 / 666-12-3456 / 123-00-6789")
    assert out == "ssn XXX-XX-XXXX / bad 000-12-3456 / 666-12-3456 / 123-00-6789" and (s, n) == (1, 0)


def test_scrub_rows_and_scrubbed_output_scans_clean():
    rows = [{"name": "A", "email": "a@x", "dob": "1990-01-01", "ssn_nbr": "123-45-6789", "credit_score": "700"},
            {"Name": "B", "ssn_nbr": "234-56-7890", "notes": "paid with 4111111111111111"}]
    out, stats = p.scrub_rows(rows, {"name", "email", "dob"})
    assert out == [{"ssn_nbr": "XXX-XX-XXXX", "credit_score": "700"},
                   {"ssn_nbr": "XXX-XX-XXXX", "notes": "paid with ************1111"}]
    assert stats == {"rows": 2, "ssn": 2, "pan": 1}
    table = [[r.get("ssn_nbr"), r.get("notes")] for r in out]
    assert p.leaks(p.scan(["ssn_nbr", "notes"], table), "masked") == [   # an ssn-named column stays a hint
        "USA_SSN in ssn_nbr is still present in the masked output"]
    assert p.leaks(p.scan(["ssn_nbr", "notes"], table, {"ssn_nbr": p.SSN_MASK}), "masked") == []


def test_audit_bucket():
    kms = {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
        "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": KEY}, "BucketKeyEnabled": True}]}}
    assert p.audit_bucket(kms, KEY) == []
    s3 = {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
        "SSEAlgorithm": "AES256"}, "BucketKeyEnabled": False}]}}
    assert p.audit_bucket(s3) == ["bucket: default encryption is AES256, not SSE-KMS"]
    assert "is not" in p.audit_bucket(json.loads(json.dumps(kms).replace("aaaaaaaa", "ffffffff")), KEY)[0]
    assert p.audit_bucket({}) == ["bucket: no default encryption rule"]
    by_id = json.loads(json.dumps(kms).replace(KEY, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"))
    assert p.audit_bucket(by_id, KEY) == []
    no_id = {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
        "SSEAlgorithm": "aws:kms"}, "BucketKeyEnabled": False}]}}
    assert p.audit_bucket(no_id, "alias/aws/s3") == ["bucket: S3 Bucket Key off (every object read and write calls KMS)"]
    assert p.audit_bucket(no_id, KEY)[0].startswith("bucket: no KMS key ID set")


def test_audit_security_config_job_connection():
    sc = {"SecurityConfiguration": {"Name": "sc", "EncryptionConfiguration": {
        "S3Encryption": [{"S3EncryptionMode": "SSE-KMS", "KmsKeyArn": KEY}],
        "CloudWatchEncryption": {"CloudWatchEncryptionMode": "DISABLED"},
        "JobBookmarksEncryption": {"JobBookmarksEncryptionMode": "DISABLED"}}}}
    assert len(p.audit_security_config(sc)) == 2
    off = {"SecurityConfiguration": {"EncryptionConfiguration": {"S3Encryption": [{"S3EncryptionMode": "DISABLED"}]}}}
    assert p.audit_security_config(off)[0].startswith("security config: S3 encryption is DISABLED")
    job = {"Job": {"Name": "load", "SecurityConfiguration": "sc", "DefaultArguments": {"--es_pass": "x"}}}
    assert p.audit_job(job, "sc") == ["job load: credential-looking job arguments ['--es_pass']"]
    assert p.audit_job({"Job": {"Name": "j"}}) == ["job j: no security configuration"]
    assert p.audit_job({"Job": {"Name": "j", "SecurityConfiguration": "other"}}, "sc")[0].endswith("expected sc")
    ok = {"Job": {"Name": "j", "SecurityConfiguration": "sc", "DefaultArguments": {"--secret_name": "db/creds"}}}
    assert p.audit_job(ok) == []
    conn = {"Connection": {"Name": "jdbc", "ConnectionProperties": {"USERNAME": "u", "PASSWORD": "p"}}}
    assert len(p.audit_connection(conn)) == 2
    good = {"Connection": {"Name": "c", "ConnectionProperties": {"SECRET_ID": "s", "JDBC_ENFORCE_SSL": "true"}}}
    assert p.audit_connection(good) == []
    assert p.audit_connection({"Connection": {"Name": "k", "ConnectionType": "KAFKA", "ConnectionProperties": {}}}) == []


def test_cli_scan(tmp_path):
    def write(name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8", newline="")
        return str(path)

    def write_csv(name, rows):
        path = tmp_path / name
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, quoting=csv.QUOTE_ALL)
            w.writerow(HEADER)
            w.writerows(rows)
        return str(path)

    params = write("params.json", json.dumps(SSN_ONLY))
    raw = write_csv("raw.csv", [row()])
    clean = write_csv("clean.csv", [row(ssn="###-##-####", email="", name="REDACTED")])
    assert p.main(["scan", raw, "--mode", "raw", "--glue-params", params]) == 1
    assert p.main(["scan", clean, "--redacted", "ssn=###-##-####", "--redacted", "name=REDACTED"]) == 0
    assert p.main(["scan", clean, "--redacted", "ssn=###-##-####"]) == 1      # name column still hinted
    assert p.main(["scan", clean, "--redacted", "SSN=###-##-####"]) == 2      # unknown column
    assert p.main(["scan", clean, "--allow", "nope"]) == 2
    assert p.main(["scan", raw, "--mode", "raw"]) == 2                        # raw needs params
    assert p.main(["scan", write("ragged.csv", "a,b\n1,2,123-45-6789\n")]) == 2
    assert p.main(["scan", write("dupe.csv", "ssn,ssn\n123-45-6789,###-##-####\n")]) == 2
    assert p.main(["scan", write("empty.csv", "")]) == 2
    assert p.main(["scan", write("header_only.csv", "ssn,name\n"), "--redacted", "ssn=x", "--redacted", "name=x"]) == 0
    assert p.main(["scan", write("bom.csv", "﻿ssn\n123-45-6789\n")]) == 1
    assert p.main(["scan", str(tmp_path / "missing.csv")]) == 2
    assert p.main(["scan", raw, "--mode", "raw", "--glue-params", write("bad.json", "[1, 2]")]) == 2


def test_cli_scan_parquet(tmp_path):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    pq = tmp_path / "out.PARQUET"
    pd.DataFrame({"ssn": ["###-##-####", None], "note": ["ok", "x@example.com"]}).to_parquet(pq)
    assert p.main(["scan", str(pq), "--redacted", "ssn=###-##-####"]) == 1      # e-mail in note
    assert p.main(["scan", str(pq), "--redacted", "ssn=###-##-####", "--allow", "note"]) == 0
    parts = tmp_path / "glue_out"                                                # schema drift between part files
    parts.mkdir()
    pd.DataFrame({"i": [1]}).to_parquet(parts / "part-0.parquet")
    pd.DataFrame({"i": [2], "mail": ["a@example.com"]}).to_parquet(parts / "part-1.parquet")
    assert p.main(["scan", str(parts)]) == 1
    (tmp_path / "empty_out").mkdir()
    assert p.main(["scan", str(tmp_path / "empty_out")]) == 2


def test_cli_scrub_and_audit(tmp_path, capsys):
    src, dst, enc = tmp_path / "in.csv", tmp_path / "out.csv", tmp_path / "enc.json"
    src.write_text("﻿name, Email ,ssn_nbr,note\nBob,b@x,123-45-6789,paid 4111111111111111\n", encoding="utf-8")
    assert p.main(["scrub", "--in", str(src), "--out", str(dst), "--drop", "name", "email"]) == 0
    assert json.loads(capsys.readouterr().out) == {"rows": 1, "ssn": 1, "pan": 1}
    assert dst.read_text(encoding="utf-8").splitlines() == ["ssn_nbr,note", "XXX-XX-XXXX,paid ************1111"]
    assert p.main(["scrub", "--in", str(tmp_path / "missing.csv"), "--out", str(dst)]) == 2
    enc.write_text(json.dumps({"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
        "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": KEY}, "BucketKeyEnabled": True}]}}), encoding="utf-8")
    assert p.main(["audit-glue", "--bucket-encryption", str(enc), "--kms-key-arn", KEY]) == 0
    assert p.main(["audit-glue", "--bucket-encryption", str(tmp_path / "missing.json")]) == 2
    assert p.main(["audit-glue"]) == 2                                          # no inputs isn't a clean audit
    enc.write_text("[1]", encoding="utf-8")
    assert p.main(["audit-glue", "--job", str(enc)]) == 2                       # valid JSON, not an object
    enc.write_text('{"SecurityConfiguration": {"EncryptionConfiguration": {"CloudWatchEncryption": null}}}')
    assert p.main(["audit-glue", "--security-config", str(enc)]) == 1           # nulls are findings


# ---------------------------------------------------------------- scrub regressions

def test_scrub_redacts_bare_ssns_in_ssn_named_columns_only():
    out, stats = p.scrub_rows([{"ssn": "123456789", "ref": "123456789", "tax_ssn": "123 45 6789"}], set())
    assert out == [{"ssn": "XXX-XX-XXXX", "ref": "123456789", "tax_ssn": "XXX-XX-XXXX"}] and stats["ssn"] == 2
    assert p.leaks(p.scan(["ssn"], [[out[0]["ssn"]]], {"ssn": p.SSN_MASK}), "masked") == []


def test_scrub_refuses_duplicate_headers(tmp_path):
    src = tmp_path / "dupe.csv"
    src.write_text("ssn,ssn\n123-45-6789,234-56-7890\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        p.scrub_file(str(src), str(tmp_path / "out.csv"), [])
    assert p.main(["scrub", "--in", str(src), "--out", str(tmp_path / "out.csv")]) == 2


# ---------------------------------------------------------------- the CLI as a subprocess

BLOCKED_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
BLOCKED_ENV.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                   AWS_EC2_METADATA_DISABLED="true", PYTHONDONTWRITEBYTECODE="1")


def run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=BLOCKED_ENV, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.parametrize("args,code,text", [
    (["masked_clean.csv", "--redacted", "ssn=XXX-XX-XXXX"], 0, "rows=2"),
    (["masked_leak.csv", "--redacted", "ssn=XXX-XX-XXXX"], 1, "LEAK: PHONE_NUMBER in notes"),
    (["masked_leak.csv", "--redacted", "ssn=XXX-XX-XXXX"], 1, "LEAK: USA_SSN in notes"),
    (["raw.csv", "--mode", "raw", "--glue-params", str(FIX / "detection_parameters.json")], 1,
     "EMAIL in personal_email is not in the masking config"),
    (["ragged.csv"], 2, "line 2: 3 fields, header has 2"),
])
def test_e2e_scan_fixture(args, code, text):
    r = run_cli("scan", str(FIX / args[0]), *args[1:])
    assert r.returncode == code, r.stdout + r.stderr
    assert text in r.stdout + r.stderr


def test_e2e_scrub_then_scan_is_clean(tmp_path):
    out = tmp_path / "clean.csv"
    r = run_cli("scrub", "--in", str(FIX / "scrub_input.csv"), "--out", str(out), "--drop", "name", "email")
    assert r.returncode == 0 and json.loads(r.stdout) == {"rows": 1, "ssn": 1, "pan": 1}
    assert out.read_text(encoding="utf-8").splitlines() == ["ssn,notes", "XXX-XX-XXXX,paid with **** **** **** 1111"]
    assert run_cli("scan", str(out), "--redacted", "ssn=XXX-XX-XXXX").returncode == 0


@pytest.mark.parametrize("args,code,text", [
    (["--bucket-encryption", "bucket_encryption_ok.json", "--kms-key-arn",
      "arn:aws:kms:us-east-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"], 0, "no findings"),
    (["--security-config", "security_config_s3_only.json"], 1, "CloudWatch Logs not KMS-encrypted"),
    (["--job", "masked_clean.csv"], 2, "error:"),
])
def test_e2e_audit_glue_fixture(args, code, text):
    args = [str(FIX / a) if a.endswith((".json", ".csv")) else a for a in args]
    r = run_cli("audit-glue", *args)
    assert r.returncode == code, r.stdout + r.stderr
    assert text in r.stdout + r.stderr


# ---------------------------------------------------------------- moto: real API response shapes

def test_moto_audit_glue_on_get_bucket_encryption_and_get_job_output(monkeypatch, tmp_path, capsys):
    moto = pytest.importorskip("moto")
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        import boto3

        s3, glue = boto3.client("s3"), boto3.client("glue")
        s3.create_bucket(Bucket="example-bucket")
        s3.put_bucket_encryption(Bucket="example-bucket", ServerSideEncryptionConfiguration={"Rules": [{
            "ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": KEY},
            "BucketKeyEnabled": False}]})
        glue.create_job(Name="mask-job", Role="arn:aws:iam::111122223333:role/example-glue-role",
                        Command={"Name": "glueetl", "ScriptLocation": "s3://example-bucket/job.py"},
                        DefaultArguments={"--db_password": "x", "--secret_name": "db/creds"})
        enc, job = tmp_path / "enc.json", tmp_path / "job.json"
        enc.write_text(json.dumps(s3.get_bucket_encryption(Bucket="example-bucket"), default=str))
        job.write_text(json.dumps(glue.get_job(JobName="mask-job"), default=str))
    assert p.main(["audit-glue", "--bucket-encryption", str(enc), "--kms-key-arn", KEY, "--job", str(job)]) == 1
    out = capsys.readouterr().out
    assert "S3 Bucket Key off" in out and "job mask-job: no security configuration" in out
    assert "['--db_password']" in out and "--secret_name" not in out


def test_scrub_masks_a_card_with_a_double_space_that_scan_detects():
    value = "paid 4111  1111 1111 1111"
    assert "CREDIT_CARD" in p.detect(value)
    out, _, pans = p.scrub_value(value)
    assert pans == 1 and out.endswith("1111") and "CREDIT_CARD" not in p.detect(out)



# ---------------------------------------------------------------- review regressions

def test_raw_mode_counts_only_masking_actions_on_the_right_columns():
    res = p.scan(["personal_email", "work_email"], [["a.b@example.com", "c.d@example.com"]])
    detect_only = {"EMAIL": [{"action": "DETECT"}]}
    assert p.leaks(res, "raw", detect_only) == ["EMAIL in personal_email, work_email is not masked by the masking config"]
    other_column = {"EMAIL": [{"action": "REDACT", "sourceColumns": ["work_email"]}]}
    assert p.leaks(res, "raw", other_column) == ["EMAIL in personal_email is not masked by the masking config"]
    excluded = {"EMAIL": [{"action": "SHA256_HASH", "sourceColumnsToExclude": ["work_email"]}]}
    assert p.leaks(res, "raw", excluded) == ["EMAIL in work_email is not masked by the masking config"]
    everywhere = {"EMAIL": [{"action": "DETECT"}, {"action": "PARTIAL_REDACT", "actionOptions": {"redactChar": "#"}}]}
    assert p.leaks(res, "raw", everywhere) == []


@pytest.mark.parametrize("bad", [[1], {"EMAIL": "REDACT"}, {"EMAIL": [{"sourceColumns": ["x"]}]},
                                 {"EMAIL": [{"action": "REDACT", "sourceColumns": "x"}]}])
def test_malformed_detection_parameters_are_bad_input(bad, tmp_path):
    with pytest.raises(ValueError):
        p.check_glue_params(bad)
    params = tmp_path / "params.json"
    params.write_text(json.dumps(bad), encoding="utf-8")
    assert p.main(["scan", str(FIX / "raw.csv"), "--mode", "raw", "--glue-params", str(params)]) == 2


def test_scrub_masks_cards_with_spaced_dash_separators():
    for value in ("4111 - 1111 - 1111 - 1111", "4111   1111 1111 1111"):
        out, _, pans = p.scrub_value(value)
        assert pans == 1 and "CREDIT_CARD" not in p.detect(out), value


def test_audit_glue_odd_json_shapes_are_exit_2_not_tracebacks(tmp_path):
    cases = {"--security-config": {"SecurityConfiguration": {"EncryptionConfiguration": {"S3Encryption": {"x": 1}}}},
             "--bucket-encryption": {"ServerSideEncryptionConfiguration": {"Rules": {"a": 1}}}}
    for flag, doc in cases.items():
        path = tmp_path / "odd.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        assert p.main(["audit-glue", flag, str(path)]) == 2, flag
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    assert p.main(["audit-glue", "--job", str(deep)]) == 2


def test_credentials_in_non_overridable_arguments_are_found():
    job = {"Job": {"Name": "j", "SecurityConfiguration": "sc", "NonOverridableArguments": {"--db_password": "x"}}}
    assert p.audit_job(job) == ["job j: credential-looking job arguments ['--db_password']"]


def test_a_connection_saved_with_hide_password_is_still_flagged():
    hidden = {"Connection": {"Name": "c", "ConnectionProperties": {"USERNAME": "admin", "JDBC_ENFORCE_SSL": "true"}}}
    assert p.audit_connection(hidden) == ["connection c: USERNAME without SECRET_ID, so a password is probably "
                                          "stored (get-connection --hide-password hides it); use SECRET_ID"]
    with_secret = {"Connection": {"Name": "c", "ConnectionProperties": {"USERNAME": "admin", "SECRET_ID": "s",
                                                                        "JDBC_ENFORCE_SSL": "true"}}}
    assert p.audit_connection(with_secret) == []
    auth = {"Connection": {"Name": "c", "ConnectionProperties": {"USERNAME": "admin", "JDBC_ENFORCE_SSL": "true"},
                           "AuthenticationConfiguration": {"SecretArn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:s"}}}
    assert p.audit_connection(auth) == []
