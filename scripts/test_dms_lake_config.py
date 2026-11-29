"""Tests for dms_lake_config.py: unit tests, the CLI end to end as a subprocess on fixtures, and the generated
config sent through botocore and moto's DMS (skipped without moto). Run: python -m pytest -q test_dms_lake_config.py"""

import json
import os
import subprocess
import sys
import tempfile

import pytest

import dms_lake_config as d

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "dms_lake_config.py")
FIX = os.path.join(HERE, "fixtures", "dms_lake_config")

# What the DMS console wizard produces by default: include every schema and table.
WILDCARD_MAPPING = {"rules": [{"rule-type": "selection", "rule-id": "941948515", "rule-name": "941948515",
                          "object-locator": {"schema-name": "%", "table-name": "%"},
                          "rule-action": "include", "filters": []}]}


def _refused(fn, *args, **kwargs) -> bool:
    try:
        fn(*args, **kwargs)
    except ValueError:
        return True
    return False


def test_lab_wildcard_mapping_is_flagged() -> None:
    problems = d.lint_mapping(WILDCARD_MAPPING, "mysql")
    assert {p.split("'")[1] for p in problems} == set(d.SYSTEM_SCHEMAS["mysql"])
    assert len(d.lint_mapping(WILDCARD_MAPPING, "postgres")) == len(d.SYSTEM_SCHEMAS["postgres"])


def test_generated_mapping_includes_only_named_schemas_and_lints_clean() -> None:
    m = d.table_mapping("mysql", ["loans"])
    sel = [r for r in m["rules"] if r["rule-type"] == "selection"]
    includes = [r for r in sel if r["rule-action"] == "include"]
    assert [r["object-locator"] for r in includes] == [{"schema-name": "loans", "table-name": "%"}]
    excluded = {r["object-locator"]["schema-name"] for r in sel if r["rule-action"] == "exclude"}
    assert excluded == set(d.SYSTEM_SCHEMAS["mysql"])
    ids = [r["rule-id"] for r in m["rules"]]
    names = [r["rule-name"] for r in m["rules"]]
    assert all(i.isdigit() for i in ids)  # DMS wants numeric-string ids
    assert len(set(ids)) == len(ids) and len(set(names)) == len(names)  # and unique ids and names
    assert d.lint_mapping(m, "mysql") == []


def test_change_seq_transformation_rule() -> None:
    m = d.table_mapping("postgres", ["public"])
    (t,) = [r for r in m["rules"] if r["rule-type"] == "transformation"]
    assert t["rule-action"] == "add-column" and t["rule-target"] == "column"
    assert t["value"] == d.SEQ_COLUMN and t["expression"] == "$AR_H_CHANGE_SEQ"
    assert t["object-locator"] == {"schema-name": "public", "table-name": "%"}
    assert not [r for r in d.table_mapping("postgres", ["public"], change_seq=False)["rules"]
                if r["rule-type"] == "transformation"]


def test_wildcard_plus_explicit_excludes_passes_lint() -> None:
    rules = WILDCARD_MAPPING["rules"] + [d._rule(100 + i, s, "%", "exclude") for i, s in enumerate(d.SYSTEM_SCHEMAS["postgres"])]
    assert d.lint_mapping({"rules": rules}, "postgres") == []


def test_partial_or_pattern_exclude_still_leaks() -> None:
    one_table = WILDCARD_MAPPING["rules"] + [d._rule(9, "mysql", "user", "exclude")]
    assert any("'mysql'" in p for p in d.lint_mapping({"rules": one_table}, "mysql"))
    pattern = WILDCARD_MAPPING["rules"] + [d._rule(9, "mysql", "u%", "exclude")]
    assert any("'mysql'" in p for p in d.lint_mapping({"rules": pattern}, "mysql"))


def test_explicit_rule_on_system_schema_is_flagged() -> None:
    explicit = {"rules": [d._rule(1, "loans", "%", "include"), d._rule(2, "mysql", "user", "explicit")]}
    assert d.lint_mapping(explicit, "mysql") == ["system schema 'mysql' is selected and not excluded"]


def test_malformed_rules_raise_value_error() -> None:
    no_locator = {"rules": [{"rule-type": "selection", "rule-id": "1", "rule-action": "include"}]}
    bad_action = {"rules": [d._rule(1, "loans", "%", "include") | {"rule-action": "maybe"}]}
    assert _refused(d.lint_mapping, no_locator, "mysql") and _refused(d.lint_mapping, bad_action, "mysql")
    for bad in ([], {"rules": "x"}, {"rules": ["x"]}, {}):  # a list file, no rules, a rule that isn't an object
        assert _refused(d.lint_mapping, bad, "mysql"), bad
    for locator in ("mysql", {"schema-name": 5}, {"schema-name": "mysql", "table-name": ["user"]}):
        rule = {"rule-type": "selection", "rule-id": "1", "object-locator": locator, "rule-action": "include"}
        assert _refused(d.lint_mapping, {"rules": [rule]}, "mysql"), locator


def test_like_patterns_match_like_dms() -> None:
    assert d._like("%", "performance_schema")
    assert d._like("perf%", "PERFORMANCE_SCHEMA")  # case-insensitive
    assert d._like("sy_", "sys") and not d._like("sy_", "system")
    assert not d._like("loans", "loans2")
    assert d._like("a.b", "a.b") and not d._like("a.b", "axb")  # '.' is literal, not a regex wildcard


def test_mapping_refuses_bad_input() -> None:
    for bad in (["%"], ["mysql"], ["Sys"], [], ["loans", "loans"]):
        assert _refused(d.table_mapping, "mysql", bad), bad
    assert _refused(d.table_mapping, "oracle", ["x"])


def test_s3_settings() -> None:
    s = d.s3_target_settings()
    assert s["DataFormat"] == "parquet" and s["IncludeOpForFullLoad"] is True
    assert s["TimestampColumnName"] == d.TS_COLUMN and "EncryptionMode" not in s
    k = d.s3_target_settings("arn:aws:kms:us-east-1:111122223333:key/abc", cdc_batch_seconds=30)
    assert k["EncryptionMode"] == "SSE_KMS" and k["CdcMaxBatchInterval"] == 30
    assert d.s3_target_settings("arn:aws-us-gov:kms:us-gov-west-1:111122223333:key/abc")["EncryptionMode"] == "SSE_KMS"
    assert _refused(d.s3_target_settings, "alias/lake") and _refused(d.s3_target_settings, cdc_batch_seconds=0)


def test_current_state_view_sql() -> None:
    sql = d.current_state_view_sql("loan_db", "loans", ["accountnum"])
    assert sql.startswith('CREATE OR REPLACE VIEW "loan_db"."loans_current" AS')
    # same-second changes are ordered by the change sequence, not picked arbitrarily
    assert 'PARTITION BY "accountnum" ORDER BY "dms_commit_ts" DESC, "dms_change_seq" DESC' in sql
    assert "dms_rn = 1" in sql and "coalesce(\"op\", 'I') <> 'D'" in sql
    no_seq = d.current_state_view_sql("db", "T", ["a", "b"], seq_column="")
    assert 'PARTITION BY "a", "b" ORDER BY "dms_commit_ts" DESC)' in no_seq and '"db"."t_current"' in no_seq
    for bad in ({"keys": []}, {"keys": ['x" OR 1=1 --']}, {"table": "loans; DROP"}, {"view": "loans-current"}):
        args = {"database": "loan_db", "table": "loans", "keys": ["accountnum"]} | bad
        assert _refused(d.current_state_view_sql, **args), bad


def test_cli_exit_codes() -> None:
    assert d.main(["mapping", "--engine", "postgres", "--schemas", "public"]) == 0
    assert d.main(["mapping", "--engine", "mysql", "--schemas", "%"]) == 2
    assert d.main(["view", "--database", "loan-db", "--table", "public", "--keys", "accountnum"]) == 0
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "m.json")
        for content, code in ((WILDCARD_MAPPING, 1), (d.table_mapping("mysql", ["loans"]), 0)):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(content, f)
            assert d.main(["lint", path, "--engine", "mysql"]) == code
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        assert d.main(["lint", path, "--engine", "mysql"]) == 2
        with open(path, "w", encoding="utf-8") as f:
            f.write("[]")
        assert d.main(["lint", path, "--engine", "mysql"]) == 2
        assert d.main(["lint", os.path.join(tmp, "missing.json"), "--engine", "mysql"]) == 2


# ---------------------------------------------------------------- end to end: the CLI as a subprocess, and moto

def _cli(*args):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=HERE, env=env, capture_output=True, text=True,
                          timeout=60)


def test_e2e_lint_pass_fail_and_bad_input() -> None:
    ok = _cli("lint", os.path.join(FIX, "mapping_named_schemas.json"), "--engine", "mysql")
    assert ok.returncode == 0 and ok.stdout.startswith("ok:")
    leak = _cli("lint", os.path.join(FIX, "mapping_all_schemas.json"), "--engine", "mysql")
    assert leak.returncode == 1
    assert "system schema 'mysql' is selected and not excluded" in leak.stdout
    assert "system schema 'performance_schema' is selected and not excluded" in leak.stdout
    bad = _cli("lint", os.path.join(FIX, "mapping_not_an_object.json"), "--engine", "mysql")
    assert bad.returncode == 2 and "error:" in bad.stderr
    assert _cli("lint", os.path.join(FIX, "missing.json"), "--engine", "mysql").returncode == 2
    assert _cli("lint", os.path.join(FIX, "mapping_named_schemas.json"), "--engine", "oracle").returncode == 2


def test_e2e_generators_print_valid_output() -> None:
    mapping = _cli("mapping", "--engine", "postgres", "--schemas", "public")
    assert mapping.returncode == 0 and d.lint_mapping(json.loads(mapping.stdout), "postgres") == []
    settings = _cli("s3-settings", "--kms-key-arn", "arn:aws:kms:us-east-1:111122223333:key/example")
    assert settings.returncode == 0 and json.loads(settings.stdout)["EncryptionMode"] == "SSE_KMS"
    view = _cli("view", "--database", "lake_db", "--table", "loans", "--keys", "accountnum")
    assert view.returncode == 0 and view.stdout.startswith('CREATE OR REPLACE VIEW "lake_db"."loans_current"')
    assert _cli("mapping", "--engine", "mysql", "--schemas", "%").returncode == 2


def test_e2e_generated_config_accepted_by_dms_api(monkeypatch) -> None:
    """The S3 settings and table mapping go through botocore's request validation and moto's DMS, which store
    them as sent. moto doesn't run a task, so this checks shapes, not replication."""
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(name, value)
    settings = d.s3_target_settings("arn:aws:kms:us-east-1:111122223333:key/example", cdc_batch_seconds=30)
    mapping = d.table_mapping("mysql", ["loans"])
    with mock_aws():
        dms = boto3.client("dms")
        endpoint = dms.create_endpoint(
            EndpointIdentifier="lake-target", EndpointType="target", EngineName="s3",
            S3Settings={**settings, "BucketName": "example-bucket", "BucketFolder": "raw",
                        "ServiceAccessRoleArn": "arn:aws:iam::111122223333:role/dms-s3"})["Endpoint"]
        assert endpoint["S3Settings"]["IncludeOpForFullLoad"] is True
        assert endpoint["S3Settings"]["EncryptionMode"] == "SSE_KMS"
        task = dms.create_replication_task(
            ReplicationTaskIdentifier="loans-to-lake", MigrationType="full-load-and-cdc",
            SourceEndpointArn="arn:aws:dms:us-east-1:111122223333:endpoint:source",
            TargetEndpointArn=endpoint["EndpointArn"],
            ReplicationInstanceArn="arn:aws:dms:us-east-1:111122223333:rep:instance",
            TableMappings=json.dumps(mapping))["ReplicationTask"]
        stored = json.loads(task["TableMappings"])
        assert stored == mapping and d.lint_mapping(stored, "mysql") == []
