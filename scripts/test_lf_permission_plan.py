"""Tests for lf_permission_plan.py: unit tests on fakes, the CLI end to end as a subprocess on fixtures, and
apply against moto's Lake Formation (skipped without moto). Run: python -m pytest -q test_lf_permission_plan.py"""

import copy
import json
import os
import subprocess
import sys
import tempfile

import pytest

import lf_permission_plan as lf

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC_PATH = os.path.join(HERE, "fixtures", "lf_permission_plan", "lake_spec.example.json")
with open(SPEC_PATH, encoding="utf-8") as _f:
    SPEC = json.load(_f)

ACCT = "arn:aws:iam::111122223333:"
BA, MGR, DIR = ACCT + "role/Analysts", ACCT + "role/Managers", ACCT + "role/Director"
IMPORT, ADMIN = ACCT + "role/LakeImportRole", ACCT + "role/LakeAdmin"
DB, LOAN, DEP = "finance-db", "loans", "deposits"
BA_COLS = ["name", "address", "emailaddress", "phonenumber", "incomeamount", "loantype"]


def _row(principal, resource, perms, grantable=()):
    return {"Principal": {"DataLakePrincipalIdentifier": principal}, "Resource": resource,
            "Permissions": list(perms), "PermissionsWithGrantOption": list(grantable)}


def _cols(table, names=None, excluded=None):
    t = {"CatalogId": "111122223333", "DatabaseName": DB, "Name": table}
    if names is not None:
        t["ColumnNames"] = names
    else:
        t["ColumnWildcard"] = {"ExcludedColumnNames": excluded} if excluded else {}
    return {"TableWithColumns": t}


def _table(table):
    return {"Table": {"CatalogId": "111122223333", "DatabaseName": DB, "Name": table}}


# ListPermissions once the spec is applied. "All data access" shows up both ways (Table, and TableWithColumns
# with ColumnWildcard); both are used here on purpose.
END_STATE = {"PrincipalResourcePermissions": [
    _row(IMPORT, {"Database": {"Name": DB}}, ["CREATE_TABLE"]),
    _row(ADMIN, {"Database": {"Name": DB}}, ["ALL", "ALTER", "CREATE_TABLE", "DESCRIBE", "DROP"]),
    _row(BA, _cols(LOAN, ["loantype", "name", "address", "emailaddress", "phonenumber", "incomeamount"]), ["SELECT"]),
    _row(MGR, _cols(LOAN), ["SELECT"]),
    _row(DIR, _table(LOAN), ["SELECT"], ["SELECT"]),
    _row(DIR, _cols(DEP), ["SELECT"], ["SELECT"]),
    _row(BA, _table(DEP), ["SELECT"]),
]}


def _listing(*rows):
    return {"PrincipalResourcePermissions": list(rows)}


def _refused(spec) -> bool:
    return bool(lf.validate(spec))


def test_spec_file_is_valid_and_matches_end_state() -> None:
    assert lf.validate(SPEC) == []
    assert lf.plan(SPEC, END_STATE) == ([], [])  # the data lake admin's grants are ignored, not "extra"


def test_validate_refuses_bad_grants() -> None:
    g = {"principal": BA, "database": DB, "table": LOAN, "permissions": ["SELECT"]}
    assert not _refused({"grants": [g]})
    assert not _refused({"grants": [g | {"columns": ["name"], "grantable": ["SELECT"]}]})  # docs allow it
    assert _refused({"grants": [g | {"grantable": ["DROP"]}]})                    # grantable not granted
    assert _refused({"grants": [g | {"permissions": ["ALTER"], "columns": ["name"]}]})  # columns need SELECT
    assert _refused({"grants": [g | {"columns": ["a"], "excluded_columns": ["b"]}]})
    assert _refused({"grants": [g | {"principal": lf.IAM_ALLOWED}]})
    assert _refused({"grants": [{"principal": BA, "database": DB, "permissions": ["SELECT"]}]})  # not a DB perm
    assert _refused({"grants": [{"principal": BA, "database": DB}]})
    assert _refused({"grants": [g, g | {"table": LOAN.upper(), "grantable": ["SELECT"]}]})  # same grant, two answers
    assert _refused({"grants": "not a list"}) and _refused({"grants": ["not an object"]})


def test_all_implies_the_rest() -> None:
    spec = {"grants": [{"principal": ADMIN, "database": DB, "permissions": ["ALL"]}]}
    listing = _listing(_row(ADMIN, {"Database": {"Name": DB}}, ["ALL", "ALTER", "CREATE_TABLE", "DESCRIBE", "DROP"]))
    assert lf.plan(spec, listing) == ([], [])


def test_entries_shapes() -> None:
    e = lf.entries(SPEC, catalog_id="111122223333")
    assert [x["Id"] for x in e] == [str(i) for i in range(len(SPEC["grants"]))]
    assert e[0]["Resource"] == {"Database": {"CatalogId": "111122223333", "Name": DB}}
    assert e[0]["PermissionsWithGrantOption"] == []
    assert e[1]["Resource"]["TableWithColumns"]["ColumnNames"] == BA_COLS
    assert e[2]["Resource"] == {"Table": {"CatalogId": "111122223333", "DatabaseName": DB, "Name": LOAN}}
    assert e[3]["PermissionsWithGrantOption"] == ["SELECT"] and e[5]["PermissionsWithGrantOption"] == []
    excl = lf.entries({"grants": [{"principal": BA, "database": "d", "table": "t", "permissions": ["SELECT"],
                                   "excluded_columns": ["ssn"]}]})
    assert excl[0]["Resource"]["TableWithColumns"]["ColumnWildcard"] == {"ExcludedColumnNames": ["ssn"]}


def test_plan_finds_missing_and_extra() -> None:
    state = copy.deepcopy(END_STATE)
    rows = state["PrincipalResourcePermissions"]
    rows.remove(_row(BA, _table(DEP), ["SELECT"]))                 # one grant not made yet
    rows.append(_row(BA, _cols(LOAN, ["accountnum"]), ["SELECT"]))  # analyst got a sensitive column
    rows.append(_row(MGR, _cols(LOAN), ["SELECT"], ["SELECT"]))     # manager can re-grant
    missing, extra = lf.plan(SPEC, state)
    assert [(p.principal, p.resource[2], p.permission) for p in missing] == [(BA, DEP, "SELECT")]
    assert {(p.principal, p.resource[3], p.grantable) for p in extra} == {(BA, ("accountnum",), False),
                                                                         (MGR, ("*",), True)}


def test_grant_option_matters() -> None:
    state = copy.deepcopy(END_STATE)
    rows = state["PrincipalResourcePermissions"]
    rows[rows.index(_row(DIR, _cols(DEP), ["SELECT"], ["SELECT"]))] = _row(DIR, _cols(DEP), ["SELECT"])
    missing, extra = lf.plan(SPEC, state)
    assert len(missing) == 1 and missing[0].grantable and len(extra) == 1 and not extra[0].grantable


def test_audit() -> None:
    sens = SPEC["sensitive_columns"]
    findings = lf.audit(END_STATE, sens)
    # Managers and Director read the sensitive loan columns (not the analysts); every grant option is listed too
    assert len(findings) == 3
    assert any(f.startswith(MGR) and "accountnum" in f for f in findings)
    assert any(f.startswith(DIR) and "sensitive" in f and "can grant it on" in f for f in findings)
    assert any(f.startswith(DIR) and "can grant SELECT on finance-db.deposits" in f for f in findings)
    wildcard = _listing(_row(MGR, {"Table": {"DatabaseName": DB, "TableWildcard": {}}}, ["SELECT"]))
    assert "sensitive" in lf.audit(wildcard, sens)[0]  # SELECT on all tables covers the loan table
    super_ = _listing(_row(MGR, _table(LOAN), ["ALL", "ALTER", "DELETE", "DESCRIBE", "DROP", "INSERT"]))
    assert "sensitive" in lf.audit(super_, sens)[0]  # ALL (Super) on the table reads every column
    hidden = _listing(_row(MGR, _cols(LOAN, excluded=["accountnum", "loanapproval", "loanamount"]), ["SELECT"]))
    assert lf.audit(hidden, sens) == []
    partly = _listing(_row(MGR, _cols(LOAN, excluded=["AccountNum"]), ["SELECT"]))  # case-insensitive
    assert "['loanamount', 'loanapproval']" in lf.audit(partly, sens)[0]
    iam = _listing(_row(lf.IAM_ALLOWED, {"Database": {"Name": DB}}, ["ALL"]))
    assert "IAM policies alone" in lf.audit(iam, sens)[0]
    granter = _listing(_row(IMPORT, {"Database": {"Name": DB}}, ["CREATE_TABLE"], ["CREATE_TABLE"]))
    assert "can grant CREATE_TABLE on database finance-db" in lf.audit(granter, sens)[0]


def test_audit_reports_grants_it_cannot_resolve() -> None:
    tag_and_filter = _listing(
        _row(BA, {"LFTagPolicy": {"ResourceType": "TABLE", "Expression": [{"TagKey": "domain", "TagValues": ["x"]}]}},
             ["SELECT"], ["SELECT"]),
        _row(MGR, {"DataCellsFilter": {"DatabaseName": DB, "TableName": LOAN, "Name": "allrows"}}, ["SELECT"]))
    findings = lf.audit(tag_and_filter, SPEC["sensitive_columns"])
    assert len(findings) == 2 and all("not audited here" in f for f in findings)
    assert "LFTagPolicy" in findings[0] and "(grantable)" in findings[0] and "DataCellsFilter" in findings[1]
    assert lf.unaudited(END_STATE) == []


class FakeLF:
    def __init__(self, fail_ids=()):
        self.calls, self.fail_ids = [], set(fail_ids)

    def batch_grant_permissions(self, **kwargs):
        assert len(kwargs["Entries"]) <= lf.BATCH_LIMIT
        self.calls.append(kwargs)
        return {"Failures": [{"RequestEntry": {"Id": e["Id"]}, "Error": {"ErrorCode": "AccessDeniedException"}}
                             for e in kwargs["Entries"] if e["Id"] in self.fail_ids]}


def test_apply_batches_and_reports_failures() -> None:
    big = {"grants": [{"principal": f"{ACCT}role/u{i}", "database": DB, "permissions": ["DESCRIBE"]}
                      for i in range(45)]}
    fake = FakeLF(fail_ids={"44"})
    failures = lf.apply(big, lf=fake, catalog_id="111122223333")
    assert [len(c["Entries"]) for c in fake.calls] == [20, 20, 5]
    assert all(c["CatalogId"] == "111122223333" for c in fake.calls)
    assert [f["RequestEntry"]["Id"] for f in failures] == ["44"] and not failures[0].get("Raised")

    class Throttled(FakeLF):
        def batch_grant_permissions(self, **kwargs):
            if kwargs["Entries"][0]["Id"] == "20":
                raise RuntimeError("ThrottlingException")
            return super().batch_grant_permissions(**kwargs)

    flaky = Throttled()
    failures = lf.apply(big, lf=flaky, catalog_id="111122223333")
    assert len(failures) == 20 and failures[0]["Error"]["ErrorCode"] == "RuntimeError"  # batch 2 reported, 3 sent
    assert all(f["Raised"] for f in failures)
    assert [len(c["Entries"]) for c in flaky.calls] == [20, 5]


def test_cli_exit_codes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cur, bad = os.path.join(tmp, "cur.json"), os.path.join(tmp, "bad.json")
        with open(cur, "w", encoding="utf-16") as f:                 # PowerShell 5 `>` output
            json.dump(END_STATE, f)
        with open(bad, "w", encoding="utf-8") as f:
            json.dump({"grants": [{"principal": BA, "database": "d", "permissions": ["SELECT"]}]}, f)
        assert lf.main(["plan", "--spec", SPEC_PATH, "--current", cur]) == 0
        assert lf.main(["audit", "--current", cur, "--spec", SPEC_PATH]) == 1
        assert lf.main(["audit", "--current", cur]) == 1  # no sensitive columns, but grant options still listed
        assert lf.main(["plan", "--spec", os.path.join(tmp, "missing.json"), "--current", cur]) == 2  # no traceback
        assert lf.main(["entries", "--spec", bad]) == 2
        assert lf.main(["apply", "--spec", SPEC_PATH]) == 0  # dry run, no AWS call
        with open(cur, "w", encoding="utf-8") as f:
            f.write("{not json")
        assert lf.main(["plan", "--spec", SPEC_PATH, "--current", cur]) == 2
        with open(cur, "w", encoding="utf-8") as f:
            f.write("[]")
        assert lf.main(["audit", "--current", cur]) == 2


# ---------------------------------------------------------------- end to end: the CLI as a subprocess, and moto


SCRIPT = os.path.join(HERE, "lf_permission_plan.py")
FIX = os.path.join(HERE, "fixtures", "lf_permission_plan")


def _cli(*args):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=env, capture_output=True, text=True,
                          timeout=60)


def test_e2e_plan_in_sync_drift_and_bad_spec() -> None:
    ok = _cli("plan", "--spec", SPEC_PATH, "--current", os.path.join(FIX, "list_permissions_in_sync.json"))
    assert ok.returncode == 0 and ok.stdout.strip() == "in sync"
    drift = _cli("plan", "--spec", SPEC_PATH, "--current", os.path.join(FIX, "list_permissions_drift.json"))
    assert drift.returncode == 1
    assert f"GRANT  {BA} SELECT on finance-db.deposits (all columns)" in drift.stdout
    assert f"EXTRA  {BA} SELECT on finance-db.loans (columns ['accountnum'])" in drift.stdout
    bad = _cli("entries", "--spec", os.path.join(FIX, "spec_invalid.json"))
    assert bad.returncode == 2 and "IAM_ALLOWED_PRINCIPALS" in bad.stderr and bad.stdout == ""


def test_e2e_audit_and_dry_run() -> None:
    audit = _cli("audit", "--current", os.path.join(FIX, "list_permissions_drift.json"), "--spec", SPEC_PATH)
    assert audit.returncode == 1
    assert f"{BA} can SELECT sensitive ['accountnum'] in finance-db.loans" in audit.stdout
    dry = _cli("apply", "--spec", SPEC_PATH)          # no --yes: prints the entries, never calls AWS
    assert dry.returncode == 0 and len(json.loads(dry.stdout)) == len(SPEC["grants"]) and "dry run" in dry.stderr
    missing = _cli("audit", "--current", os.path.join(FIX, "missing.json"))
    assert missing.returncode == 2 and "error:" in missing.stderr


def test_e2e_apply_against_moto_then_plan_is_in_sync(tmp_path, monkeypatch) -> None:
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(name, value)
    with mock_aws():
        assert lf.main(["apply", "--spec", SPEC_PATH, "--yes"]) == 0          # BatchGrantPermissions
        listing = boto3.client("lakeformation").list_permissions()
        listing.pop("ResponseMetadata", None)
        current = tmp_path / "current.json"
        current.write_text(json.dumps(listing), encoding="utf-8")
        assert len(listing["PrincipalResourcePermissions"]) == len(SPEC["grants"])
        # moto 5.1's batch_grant_permissions reads "PermissionsWithGrantOptions" (sic), so it drops grant options
        # that GrantPermissions keeps. Accept in sync, or differences that are only the grant option.
        missing, extra = lf.plan(SPEC, listing)
        assert {p[:3] for p in missing} == {p[:3] for p in extra}
        assert all(p.grantable for p in missing) and not any(p.grantable for p in extra)
        assert lf.main(["plan", "--spec", SPEC_PATH, "--current", str(current)]) == (1 if missing else 0)
        findings = lf.audit(listing, SPEC["sensitive_columns"])
        assert any(f.startswith(MGR) and "accountnum" in f for f in findings)
