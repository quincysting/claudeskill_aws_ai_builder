"""Self-test for ddb_item_check.py. No AWS needed.

Run: python -m pytest -q test_ddb_item_check.py
"""
import json

import pytest

from ddb_item_check import InputError, build, check, key_schema, main, put_item_command, sample_types

# describe-table and scan output for a table keyed uuid (S) + end_date (S), where every row uses the
# sentinel end_date = "null" and stores score as a String
TABLE = {"Table": {"TableName": "example_scores",
                   "KeySchema": [{"AttributeName": "uuid", "KeyType": "HASH"},
                                 {"AttributeName": "end_date", "KeyType": "RANGE"}],
                   "AttributeDefinitions": [{"AttributeName": "uuid", "AttributeType": "S"},
                                            {"AttributeName": "end_date", "AttributeType": "S"}]}}
SCAN = {"Items": [{"uuid": {"S": f"{n}-000-0000"}, "end_date": {"S": "null"}, "score": {"S": s}}
                  for n, s in (("100", "300"), ("200", "650"), ("300", "850"), ("400", "710"))]}


def codes(findings):
    return {f.code for f in findings}


def run_check(item):
    keys, samples = key_schema(TABLE), sample_types(SCAN["Items"])
    return check(build(item, keys, samples), keys, samples, SCAN["Items"])


def test_new_item_builds_with_the_tables_string_types():
    keys, samples = key_schema(TABLE), sample_types(SCAN["Items"])
    typed = build({"uuid": "999-000-0000", "end_date": "null", "score": 650.0}, keys, samples)
    assert typed == {"uuid": {"S": "999-000-0000"}, "end_date": {"S": "null"}, "score": {"S": "650"}}
    assert codes(check(typed, keys, samples, SCAN["Items"])) == {"key.null_string"}


@pytest.mark.parametrize("item,code", [
    ({"uuid": "999-000-0000", "score": "650"}, "key.missing"),             # forgot end_date (console refuses too)
    ({"uuid": "999-000-0000", "end_date": "NULL", "score": "650"}, "key.value"),  # wrong sentinel -> never found
    ({"uuid": "999-000-0000", "end_date": "null", "score": {"N": "650"}}, "attr.type"),  # typed as Number
    ({"uuid": {"N": "1"}, "end_date": "null", "score": "650"}, "key.type"),
    ({"uuid": "", "end_date": "null", "score": "650"}, "key.empty"),
    ({"uuid": "999-000-0000", "end_date": "null"}, "attr.missing"),
    ({"uuid": "100-000-0000", "end_date": "null", "score": "1"}, "key.exists"),
    ({"uuid": "x", "end_date": "null", "score": "1", "tier": "gold"}, "attr.new"),
    ({"uuid": "x", "end_date": "null", "score": {"S": 650}}, "value.invalid"),
    ({"uuid": "x", "end_date": "null", "score": "1", "z": {"NULL": False}}, "value.invalid"),
    ({"uuid": "x", "end_date": "null", "score": "1", "z": {"SS": []}}, "value.invalid"),
    ({"uuid": "x", "end_date": "null", "score": "1", "z": {"N": "nan"}}, "value.invalid"),
])
def test_check_findings(item, code):
    assert code in codes(run_check(item))


def test_build_types_without_samples_and_number_tables():
    keys = key_schema(TABLE)
    typed = build({"uuid": "a", "end_date": "null", "n": 3, "x": 0.5, "f": True, "z": None, "l": [1, "x"],
                   "m": {"k": 1}}, keys, {})
    assert typed["n"] == {"N": "3"} and typed["x"] == {"N": "0.5"} and typed["f"] == {"BOOL": True}
    assert typed["z"] == {"NULL": True} and typed["l"] == {"L": [{"N": "1"}, {"S": "x"}]}
    assert typed["m"] == {"M": {"k": {"N": "1"}}}
    numeric = sample_types([{"uuid": {"S": "a"}, "end_date": {"S": "null"}, "score": {"N": "5"}}])
    assert build({"uuid": "b", "end_date": "null", "score": "650"}, keys, numeric)["score"] == {"N": "650"}
    # a non-numeric string for an N attribute is a finding (exit 1), not bad input
    typed = build({"uuid": "b", "end_date": "null", "score": "high"}, keys, numeric)
    assert typed["score"] == {"S": "high"} and "attr.type" in codes(check(typed, keys, numeric))
    with pytest.raises(InputError):
        key_schema({"Table": {}})


def test_put_item_command_uses_placeholder():
    cmd = put_item_command("example_scores", key_schema(TABLE))
    assert 'attribute_not_exists(#pk)' in cmd and '"#pk=uuid"' in cmd   # uuid is a reserved word
    assert "attribute_not_exists(uuid)" not in cmd and "{" not in cmd     # shorthand survives PowerShell 5.1


def test_numbers_and_schema_validation():
    from ddb_item_check import valid_number
    for ok in ("650", "-1.5", ".5", "5.", "+5", "1e125", "0", "0.000"):
        assert valid_number(ok), ok
    for bad in ("nan", "inf", "1_000", "1e999", "1e-131", "1" * 39, "", " 650"):
        assert not valid_number(bad), bad
    assert build({"uuid": "a", "end_date": "null", "big": 10 ** 400}, key_schema(TABLE), {})["big"]["N"].startswith("1")
    for table in ({"Table": {"KeySchema": [], "AttributeDefinitions": []}},
                  {"Table": {"KeySchema": [{"AttributeName": "a", "KeyType": "RANGE"}],
                             "AttributeDefinitions": [{"AttributeName": "a", "AttributeType": "S"}]}},
                  {"Table": {"KeySchema": [{"AttributeName": "a", "KeyType": "HASH"}],
                             "AttributeDefinitions": [{"AttributeName": "a"}]}}):
        with pytest.raises(InputError):
            key_schema(table)


def test_cli(tmp_path, capsys):
    t, s = tmp_path / "t.json", tmp_path / "s.json"
    t.write_text(json.dumps(TABLE), encoding="utf-16")          # PowerShell 5.1 `>` output
    s.write_text(json.dumps(SCAN), encoding="utf-8")
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps({"uuid": "999-000-0000", "end_date": "null", "score": 650}), encoding="utf-8")
    bad.write_text(json.dumps({"uuid": "999-000-0000", "score": 650}), encoding="utf-8")
    assert main(["build", str(good), "--table", str(t), "--items", str(s)]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["score"] == {"S": "650"} and "--table-name example_scores" in out.err
    assert main(["check", str(bad), "--table", str(t), "--items", str(s)]) == 1
    assert "key.missing" in capsys.readouterr().err
    assert main(["check", str(good), "--table", str(tmp_path / "missing.json")]) == 2
    sentinel = tmp_path / "sentinel.json"
    sentinel.write_text(json.dumps({"uuid": "999-000-0000", "end_date": "NULL", "score": "650"}), encoding="utf-8")
    assert main(["check", str(sentinel), "--table", str(t), "--items", str(s)]) == 0     # warning only
    assert main(["check", str(sentinel), "--table", str(t), "--items", str(s), "--strict"]) == 1
    capsys.readouterr()
    assert main(["build", str(good), "--table", str(t)]) == 0                           # no samples
    assert "samples.none" in capsys.readouterr().err
    s.write_text("[]", encoding="utf-8")
    assert main(["check", str(good), "--table", str(t), "--items", str(s)]) == 2


# ------------------------------------------------------------ end to end
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "ddb_item_check.py"
FIX = HERE / "fixtures" / "ddb_item_check"
NO_AWS = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
NO_AWS.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
              PYTHONDONTWRITEBYTECODE="1")


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=NO_AWS, capture_output=True, text=True,
                          timeout=60)


def test_e2e_cli_check_and_build_on_fixtures():
    samples = ["--table", str(FIX / "table.json"), "--items", str(FIX / "items.json")]
    good = run("check", str(FIX / "good_item.json"), *samples)
    assert good.returncode == 0 and "key.null_string" in good.stderr
    built = run("build", str(FIX / "good_item.json"), *samples)
    assert built.returncode == 0 and json.loads(built.stdout)["score"] == {"S": "650"}
    assert "attribute_not_exists(#pk)" in built.stderr
    number = run("check", str(FIX / "score_as_number.json"), *samples)
    assert number.returncode == 1 and "ERROR attr.type" in number.stderr
    sentinel = run("check", str(FIX / "wrong_sentinel.json"), *samples)
    assert sentinel.returncode == 0 and "WARN key.value" in sentinel.stderr
    assert run("check", str(FIX / "wrong_sentinel.json"), *samples, "--strict").returncode == 1
    bad = run("check", str(FIX / "not_json.json"), *samples)
    assert bad.returncode == 2 and "ERROR input" in bad.stderr


def test_e2e_built_item_is_found_by_the_reader_in_moto(monkeypatch, tmp_path):
    """describe-table and scan come from moto; the item `build` prints is written with the suggested condition,
    and a reader that asks for the sentinel finds it. The wrong-sentinel row is stored but never found."""
    pytest.importorskip("moto")
    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        ddb.create_table(TableName="example_scores", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "uuid", "KeyType": "HASH"},
                                    {"AttributeName": "end_date", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "uuid", "AttributeType": "S"},
                                               {"AttributeName": "end_date", "AttributeType": "S"}])
        for item in json.loads((FIX / "items.json").read_text())["Items"]:
            ddb.put_item(TableName="example_scores", Item=item)
        table, items = tmp_path / "table.json", tmp_path / "items.json"
        table.write_text(json.dumps(ddb.describe_table(TableName="example_scores"), default=str))
        items.write_text(json.dumps({"Items": ddb.scan(TableName="example_scores")["Items"]}))

        typed = tmp_path / "item.json"
        assert main(["build", str(FIX / "good_item.json"), "--table", str(table), "--items", str(items)]) == 0
        # main printed the typed item; rebuild it the same way for the put
        keys, samples = key_schema(json.loads(table.read_text())), sample_types(json.loads(items.read_text())["Items"])
        typed.write_text(json.dumps(build(json.loads((FIX / "good_item.json").read_text()), keys, samples)))
        ddb.put_item(TableName="example_scores", Item=json.loads(typed.read_text()),
                     ConditionExpression="attribute_not_exists(#pk)", ExpressionAttributeNames={"#pk": "uuid"})
        reader_key = {"uuid": {"S": "999-000-0000"}, "end_date": {"S": "null"}}
        found = ddb.get_item(TableName="example_scores", Key=reader_key)["Item"]
        assert found["score"] == {"S": "650"}                                      # the reader's ['S'] works

        assert main(["check", str(FIX / "wrong_sentinel.json"), "--table", str(table), "--items", str(items),
                     "--strict"]) == 1
        wrong = build(json.loads((FIX / "wrong_sentinel.json").read_text()), keys, samples)
        ddb.put_item(TableName="example_scores", Item={**wrong, "uuid": {"S": "888-000-0000"}})
        assert "Item" not in ddb.get_item(TableName="example_scores",
                                          Key={"uuid": {"S": "888-000-0000"}, "end_date": {"S": "null"}})
