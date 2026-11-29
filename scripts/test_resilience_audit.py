"""Tests for resilience_audit.py. No AWS needed: the live path runs against botocore Stubber or fakes.

Run: python -m pytest -q test_resilience_audit.py

The fixture is a typical workload in boto3 shapes (placeholder account and names): an ASG
of 2/2/2 with EC2 health checks, an Aurora writer and a reader in another AZ, one vault without Vault Lock, and
a plan whose only rule runs every 12 hours in Australia/Sydney time with the default 8-hour start window.
"""
from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import resilience_audit as ra

try:
    ZoneInfo("Australia/Sydney")
except Exception:  # Windows without tzdata: every non-UTC rule would be "unparsed"
    pytest.skip("needs a time-zone database: pip install tzdata", allow_module_level=True)

FINAL_PATH = Path(__file__).parent / "fixtures" / "resilience_audit" / "workload_snapshot.json"
FINAL = json.loads(FINAL_PATH.read_text(encoding="utf-8"))
RESOURCE_BUCKET = "arn:aws:s3:::resource-bucket-example"
DDB_TABLE = "arn:aws:dynamodb:us-east-1:111122223333:table/app-table"


def codes(findings) -> set[tuple[str, str]]:
    return {(f.level, f.code) for f in findings}


def rule(snap: dict) -> dict:
    return snap["BackupPlans"][0]["BackupPlan"]["Rules"][0]


def utc_rule(snap: dict, window: int = 60) -> dict:
    """Make the rule UTC with a short start window, so only the schedule itself counts."""
    r = rule(snap)
    r["ScheduleExpressionTimezone"], r["StartWindowMinutes"] = "UTC", window
    return r


# ---------------------------------------------------------------- schedules

@pytest.mark.parametrize("expr, hours", [
    ("cron(30 0/12 ? * * *)", 12),        # every 12 hours
    ("cron(0 5 ? * * *)", 24),            # daily
    ("cron(30 * ? * * *)", 1),            # hourly
    ("cron(*/15 * ? * * *)", 0.25),
    ("cron(0 0,6,18 ? * * *)", 12),       # uneven list: worst gap counts
    ("cron(0 0 ? * SUN *)", 168),
    ("cron(0 0 ? * MON-FRI *)", 72),      # Fri -> Mon
    ("cron(0 0,12 ? * MON-FRI *)", 60),   # Fri 12:00 -> Mon 00:00
    ("cron(30 0/12 ? 1-12 * *)", 12),     # full-range coarse fields behave like *
    ("cron(30 0/12 ? * SUN-SAT *)", 12),
    ("cron(0 0 1 * ? *)", 744),           # monthly: longest month is 31 days
    ("cron(0 0 31 * ? *)", 1464),         # only 31-day months: Mar 31 -> May 31 is 61 days
    ("cron(0 0 1 1/3 ? *)", 2208),        # quarterly: Jul 1 -> Oct 1 is 92 days
    ("cron(0 0 1 JAN ? *)", 8784),        # yearly, month name; 2028 is a leap year
    ("rate(12 hours)", 12),
    ("rate(1 day)", 24),
    ("rate(30 minutes)", 0.5),
])
def test_interval_hours(expr, hours):
    assert ra.interval_hours(expr) == pytest.approx(hours)


def test_interval_hours_daylight_saving():
    # Sydney leaves DST on 2026-04-05 (03:00 -> 02:00): 00:30 -> 12:30 local is 13 h of real time that day.
    assert ra.interval_hours("cron(30 0/12 ? * * *)", "Australia/Sydney") == pytest.approx(13)
    assert ra.interval_hours("cron(30 0/12 ? * * *)", "UTC") == pytest.approx(12)


@pytest.mark.parametrize("expr, tz, hours", [
    ("cron(0 2 ? * * *)", "America/New_York", 47),     # 02:00 doesn't exist on 2026-03-08: that run is skipped
    ("cron(30 2/12 ? * * *)", "America/New_York", 23),
    ("cron(30 1 ? * * *)", "Europe/London", 47),       # 01:30 doesn't exist on 2026-03-29
    ("cron(30 1 ? * * *)", "America/New_York", 25),    # ambiguous 01:30 on 2026-11-01 runs at the 2nd occurrence
])
def test_dst_skips_missing_times_and_runs_ambiguous_ones_late(expr, tz, hours):
    assert ra.interval_hours(expr, tz) == pytest.approx(hours)


def test_schedule_that_stops_firing_is_a_huge_gap():
    assert ra.interval_hours("cron(0 0 * * ? 2026)") > 24 * 365  # nothing after 2026


@pytest.mark.parametrize("expr, tz", [
    ("cron(1 2 3)", "UTC"), ("every day", "UTC"), ("cron(0 0/0 ? * * *)", "UTC"), ("cron(0 0 L * ? *)", "UTC"),
    ("cron(0 25 ? * * *)", "UTC"), ("rate(0 hours)", "UTC"), ("cron(0 5-2 ? * * *)", "UTC"),
    ("cron(0 0 1 1 ? 2035)", "UTC"), ("cron(0 0 ? * * *)", "Mars/Olympus"), ("cron(0 0, ? * * *)", "UTC"),
    ("cron(0 /5 ? * * *)", "UTC"), ("cron(0 0 31 12 ? 2025)", "UTC"),
])
def test_interval_hours_rejects(expr, tz):
    with pytest.raises(ValueError):
        ra.interval_hours(expr, tz)


@pytest.mark.parametrize("change", [
    {"ScheduleExpression": "cron(0 0 1 1 ? 2035)"},      # no runs in the horizon
    {"ScheduleExpression": "cron(0 0 31 12 ? 2025)"},    # runs only in the padding day before it
    {"ScheduleExpressionTimezone": "Mars/Olympus"},      # also what a Windows box without tzdata hits
    {"StartWindowMinutes": 30},                          # AWS minimum is 60
])
def test_unusable_schedule_fails_closed(change):
    snap = copy.deepcopy(FINAL)
    rule(snap).update(change)
    found = ra.audit(snap, rpo_hours=48)  # 48 h would pass for the real schedule
    assert ("warn", "backup.schedule_unparsed") in codes(found)
    assert [f.message for f in found if f.code == "backup.rpo"] == [
        "RPO 48 h not verifiable: schedule of app-backup-rule could not be evaluated"]
    assert "backup.rpo" not in {f.code for f in ra.audit(snap)}  # no RPO asked: just the warning


# ---------------------------------------------------------------- audit: the fixture's end state

def test_end_state():
    found = ra.audit(FINAL, rpo_hours=12, min_retention_days=35, required=[RESOURCE_BUCKET, DDB_TABLE])
    assert codes(found) == {
        ("warn", "asg.ec2_health_only"), ("warn", "backup.no_copy"), ("warn", "backup.vault_unlocked"),
        ("warn", "backup.ec2_wildcard"),
        ("error", "backup.rpo"),          # every 12 h + 8 h start window + 1 h DST = 21 h between recovery points
        ("error", "backup.not_covered"),  # the table is in no selection
    }
    rpo = next(f for f in found if f.code == "backup.rpo")
    assert "21 h apart" in rpo.message
    assert [f.resource for f in found if f.code == "backup.not_covered"] == [DDB_TABLE]


def before_fixes() -> dict:
    """Before the fixes: min 1, a daily rule, and a bucket assigned while still unversioned."""
    snap = copy.deepcopy(FINAL)
    snap["AutoScalingGroups"][0]["MinSize"] = 1
    rule(snap)["ScheduleExpression"] = "cron(30 0 ? * * *)"
    snap["S3Versioning"]["resource-bucket-example"] = "Suspended"
    return snap


def test_before_fixes_fails_each_goal():
    errors = {f.code for f in ra.audit(before_fixes(), rpo_hours=24) if f.level == "error"}
    assert errors == {"asg.min_capacity", "backup.rpo", "backup.s3_unversioned"}


def test_start_window_counts_toward_rpo():
    snap = copy.deepcopy(FINAL)
    utc_rule(snap, window=60)
    assert "backup.rpo" in {f.code for f in ra.audit(snap, rpo_hours=12.5)}   # 12 + 1 = 13 h
    assert "backup.rpo" not in {f.code for f in ra.audit(snap, rpo_hours=13)}


def test_rules_are_combined_for_rpo():
    snap = copy.deepcopy(FINAL)
    first = utc_rule(snap, window=60)
    first["ScheduleExpression"] = "cron(0 0 ? * * *)"
    snap["BackupPlans"][0]["BackupPlan"]["Rules"].append({**first, "RuleName": "noon",
                                                          "ScheduleExpression": "cron(0 12 ? * * *)"})
    assert "backup.rpo" not in {f.code for f in ra.audit(snap, rpo_hours=13)}  # two daily rules = 12 h apart


def two_rule_plan(fast_keep: int, slow_keep: int) -> dict:
    """AWS's overlap example: hourly rule (1 h window) + 12-hourly rule (8 h window), both UTC."""
    snap = copy.deepcopy(FINAL)
    slow = utc_rule(snap, window=480)
    slow.update(ScheduleExpression="cron(0 0/12 ? * * *)", Lifecycle={"DeleteAfterDays": slow_keep})
    snap["BackupPlans"][0]["BackupPlan"]["Rules"].append({**slow, "RuleName": "hourly", "StartWindowMinutes": 60,
                                                          "ScheduleExpression": "cron(0 * ? * * *)",
                                                          "Lifecycle": {"DeleteAfterDays": fast_keep}})
    return snap


def rpo_message(snap: dict, rpo: float) -> str:
    return next((f.message for f in ra.audit(snap, rpo_hours=rpo) if f.code == "backup.rpo"), "")


def test_overlapping_rules_keep_the_longer_retention():
    # 12-hourly keeps longer: hourly jobs inside its 8 h window are dropped -> 23:00 ... 08:00(+1 h) = 9 h
    assert "9 h apart" in rpo_message(two_rule_plan(fast_keep=1, slow_keep=35), 8)
    # hourly keeps longer: the 12-hourly jobs are dropped -> hourly with a 1 h window = 2 h
    assert rpo_message(two_rule_plan(fast_keep=35, slow_keep=1), 2) == ""
    assert "3 h apart" not in rpo_message(two_rule_plan(fast_keep=35, slow_keep=1), 1)


def test_continuous_backup_meets_rpo_only_for_pitr_types():
    snap = copy.deepcopy(FINAL)
    rule(snap)["EnableContinuousBackup"] = True
    assert "continuous backup covers only Aurora/RDS/S3" in rpo_message(snap, 1)  # EC2 wildcard still selected
    snap["BackupPlans"][0]["Selections"][0]["Resources"].remove("arn:aws:ec2:*:*:instance/*")
    assert rpo_message(snap, 1) == ""


# ---------------------------------------------------------------- audit: compute and databases

def test_single_points_of_failure():
    snap = copy.deepcopy(FINAL)
    snap["AutoScalingGroups"][0]["AvailabilityZones"] = ["us-east-1a"]
    snap["AutoScalingGroups"][0]["TargetGroupARNs"] = []
    snap["LoadBalancers"][0]["AvailabilityZones"] = snap["LoadBalancers"][0]["AvailabilityZones"][:1]
    snap["DBInstances"][1]["AvailabilityZone"] = "us-east-1b"
    found = codes(ra.audit(snap))
    assert {("error", "asg.single_az"), ("warn", "asg.no_load_balancer"), ("error", "elb.single_az"),
            ("error", "rds.single_az")} <= found
    assert ("warn", "asg.ec2_health_only") not in found  # only reported when a load balancer is attached


@pytest.mark.parametrize("health, warned", [("EC2", True), ("EBS", True), ("EC2,EBS", True),
                                            ("ELB", False), ("EBS,ELB", False)])
def test_health_check_types(health, warned):
    snap = copy.deepcopy(FINAL)
    snap["AutoScalingGroups"][0]["HealthCheckType"] = health
    assert (("warn", "asg.ec2_health_only") in codes(ra.audit(snap))) is warned


def test_writer_only_cluster_and_unknown_az():
    snap = copy.deepcopy(FINAL)
    snap["DBClusters"][0]["DBClusterMembers"] = snap["DBClusters"][0]["DBClusterMembers"][:1]
    assert ("error", "rds.no_replica") in codes(ra.audit(snap))
    snap = copy.deepcopy(FINAL)
    snap["DBInstances"] = []  # AZs unknown: no single-AZ verdict, but say it wasn't checked
    assert {c for _, c in codes(ra.audit(snap)) if c.startswith("rds.")} == {"rds.az_unknown"}


# ---------------------------------------------------------------- audit: backups

def test_production_ready_state_is_clean():
    snap = copy.deepcopy(FINAL)
    snap["AutoScalingGroups"][0]["HealthCheckType"] = "ELB"
    r = utc_rule(snap, window=60)
    r["CopyActions"] = [{"DestinationBackupVaultArn": "arn:aws:backup:us-west-2:111122223333:backup-vault:dr"}]
    snap["BackupVaults"][0].update(Locked=True, LockDate="2020-01-01T00:00:00Z")  # compliance lock, grace over
    snap["BackupPlans"][0]["Selections"][0]["Resources"].remove("arn:aws:ec2:*:*:instance/*")
    assert ra.audit(snap, rpo_hours=13, min_retention_days=35, required=[RESOURCE_BUCKET]) == []


def test_vault_findings_once_per_vault_and_governance_mode():
    snap = copy.deepcopy(FINAL)
    rules = snap["BackupPlans"][0]["BackupPlan"]["Rules"]
    rules.append({**rules[0], "RuleName": "second"})
    assert [f.code for f in ra.audit(snap)].count("backup.vault_unlocked") == 1
    snap["BackupVaults"][0]["Locked"] = True  # no LockDate -> governance mode
    assert ("warn", "backup.vault_governance") in codes(ra.audit(snap))


def test_vault_lock_grace_period():
    snap = copy.deepcopy(FINAL)
    snap["BackupVaults"][0].update(Locked=True, LockDate="2099-01-01T00:00:00Z")
    assert ("warn", "backup.vault_lock_grace") in codes(ra.audit(snap))
    snap["BackupVaults"][0]["LockDate"] = datetime.datetime(2020, 1, 1)  # boto3 returns datetimes
    assert not {c for _, c in codes(ra.audit(snap)) if c.startswith("backup.vault")}


@pytest.mark.parametrize("resources, not_resources, warned", [
    (["arn:aws:ec2:*"], [], True),                                            # AWS doc example
    (["arn:aws:ec2:us-east-1:111122223333:instance/*"], [], True),            # account-specific
    (["arn:aws:ec2:*:*:instance/*"], ["arn:aws:s3:::unrelated"], True),       # unrelated exclusion
    (["arn:aws:ec2:*:*:instance/*"], ["arn:aws:ec2:*:*:instance/i-0abc"], False),
    (["arn:aws:ec2:us-east-1:111122223333:instance/i-0abc"], [], False),      # one named instance
])
def test_ec2_wildcard_variants(resources, not_resources, warned):
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][0].update(Resources=resources, NotResources=not_resources)
    assert ("backup.ec2_wildcard" in {f.code for f in ra.audit(snap)}) is warned


def test_retention_and_schedule_problems():
    snap = copy.deepcopy(FINAL)
    rule(snap)["Lifecycle"] = {"DeleteAfterDays": 7}
    assert ("error", "backup.retention_short") in codes(ra.audit(snap, min_retention_days=35))
    del rule(snap)["Lifecycle"]
    rule(snap)["ScheduleExpression"] = "cron(0 0 L * ? *)"
    found = codes(ra.audit(snap, rpo_hours=1))
    assert {("warn", "backup.retention_unbounded"), ("warn", "backup.schedule_unparsed")} <= found
    assert ("error", "backup.rpo") in found  # unknown interval: the RPO can't be verified, so it fails closed
    rule(snap)["ScheduleExpression"] = None
    assert ("warn", "backup.schedule_unparsed") in codes(ra.audit(snap))


def test_plan_without_rules_or_selections_and_unknown_versioning():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["BackupPlan"]["Rules"] = []
    snap["BackupPlans"][0]["Selections"] = []
    assert {("error", "backup.no_rules"), ("error", "backup.no_selection")} <= codes(ra.audit(snap))
    snap = copy.deepcopy(FINAL)
    snap["S3Versioning"] = {}
    assert ("warn", "backup.s3_versioning_unknown") in codes(ra.audit(snap))


def test_wildcard_selection_covers_required_arn():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][0]["Resources"].append("arn:aws:dynamodb:*:*:table/*")
    assert "backup.not_covered" not in {f.code for f in ra.audit(snap, required=[DDB_TABLE])}


def test_not_resources_excludes():
    snap = copy.deepcopy(FINAL)
    sel = snap["BackupPlans"][0]["Selections"][1]
    sel["Resources"], sel["NotResources"] = ["arn:aws:s3:::*"], [RESOURCE_BUCKET]
    assert ("error", "backup.not_covered") in codes(ra.audit(snap, required=[RESOURCE_BUCKET]))
    ec2 = snap["BackupPlans"][0]["Selections"][0]
    ec2["NotResources"] = ["arn:aws:ec2:us-east-1:111122223333:instance/i-0*"]  # excluding instances clears ec2_wildcard
    assert "backup.ec2_wildcard" not in {f.code for f in ra.audit(snap)}


def test_tag_and_condition_selections_are_unknown_coverage():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"].append({
        "SelectionName": "by-tag", "IamRoleArn": "arn:aws:iam::111122223333:role/backup-role", "Resources": [],
        "ListOfTags": [{"ConditionType": "STRINGEQUALS", "ConditionKey": "backup", "ConditionValue": "daily"}]})
    found = ra.audit(snap, required=[DDB_TABLE])
    assert ("warn", "backup.coverage_unknown") in codes(found) and ("error", "backup.not_covered") not in codes(found)
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][1]["Conditions"] = {
        "StringEquals": [{"ConditionKey": "aws:ResourceTag/backup", "ConditionValue": "yes"}]}
    found = ra.audit(snap, required=[RESOURCE_BUCKET, DDB_TABLE])
    assert ("warn", "backup.coverage_unknown") in codes(found)          # the bucket: depends on its tags
    assert [f.resource for f in found if f.code == "backup.not_covered"] == [DDB_TABLE]  # conditions AND, not OR


def test_named_bucket_plus_tags_is_definitely_selected():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][1]["ListOfTags"] = [
        {"ConditionType": "STRINGEQUALS", "ConditionKey": "backup", "ConditionValue": "yes"}]  # OR'ed with Resources
    snap["S3Versioning"]["resource-bucket-example"] = "Suspended"
    found = codes(ra.audit(snap, required=[RESOURCE_BUCKET]))
    assert ("error", "backup.s3_unversioned") in found and ("warn", "backup.coverage_unknown") not in found


def test_unversioned_bucket_under_all_buckets_selection():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][1]["Resources"] = ["arn:aws:s3:::*"]  # console "All buckets"
    snap["S3Versioning"]["resource-bucket-example"] = "Suspended"
    found = ra.audit(snap, required=[RESOURCE_BUCKET])
    assert [f.resource for f in found if f.code == "backup.s3_unversioned"] == ["resource-bucket-example"]


def test_empty_and_malformed_snapshots():
    assert codes(ra.audit({})) == {("error", "snapshot.empty")}
    for bad in ({"LoadBalancers": [None]}, {"BackupPlans": {}}, {"S3Versioning": []}, []):
        with pytest.raises(ValueError):
            ra.audit(bad)


# ---------------------------------------------------------------- CLI

def run(capsys, *argv) -> tuple[int, str]:
    rc = ra.main(list(argv))
    return rc, capsys.readouterr().out


def test_cli_exit_codes(tmp_path, capsys):
    final = str(FINAL_PATH)
    assert run(capsys, final, "--rpo-hours", "21")[0] == 0          # warnings only
    assert run(capsys, final, "--rpo-hours", "12")[0] == 1          # 21 h > 12 h
    assert run(capsys, final, "--strict")[0] == 1                   # warnings fail with --strict
    rc, out = run(capsys, final, "--require", DDB_TABLE, "--json")
    assert rc == 1 and {"level": "error", "code": "backup.not_covered", "resource": DDB_TABLE,
                        "message": "no backup plan selection includes it"} in json.loads(out)
    bad = tmp_path / "bad.json"
    for text in ("[1, 2]", "{not json", '{"BackupPlans": [{"BackupPlan": null}]}', '{"S3Versioning": []}'):
        bad.write_text(text, encoding="utf-8")
        assert run(capsys, str(bad))[0] == 2, text
    assert run(capsys, str(tmp_path / "missing.json"))[0] == 2
    assert run(capsys)[0] == 2                                      # neither file nor --live
    assert run(capsys, final, "--live")[0] == 2                     # both
    assert run(capsys, "--live")[0] == 2                            # --live without targets
    assert run(capsys, final, "--save", str(tmp_path / "x.json"))[0] == 2  # --save needs --live
    empty = tmp_path / "empty.json"
    empty.write_text("{}", encoding="utf-8")
    assert run(capsys, str(empty))[0] == 1                          # snapshot.empty is an error


def test_cli_reads_utf8_bom(tmp_path, capsys):
    path = tmp_path / "bom.json"
    path.write_text(json.dumps(FINAL), encoding="utf-8-sig")  # what PowerShell's Out-File writes
    assert run(capsys, str(path))[0] == 0


def test_cli_live_save_and_aws_failure(tmp_path, capsys, monkeypatch):
    pytest.importorskip("boto3")
    monkeypatch.setattr(ra, "collect", lambda *a, **k: copy.deepcopy(FINAL))
    saved = tmp_path / "snap.json"
    assert run(capsys, "--live", "--region", "us-east-1", "--asg", "g", "--save", str(saved))[0] == 0
    assert json.loads(saved.read_text(encoding="utf-8"))["BackupPlans"][0]["BackupPlanId"] == \
        FINAL["BackupPlans"][0]["BackupPlanId"]

    def boom(*a, **k):
        from botocore.exceptions import NoCredentialsError
        raise NoCredentialsError()
    monkeypatch.setattr(ra, "collect", boom)
    assert run(capsys, "--live", "--region", "us-east-1", "--asg", "g")[0] == 2  # not 1: tool failed


# ---------------------------------------------------------------- live collection, real botocore models

def test_collect_against_botocore_stubs():
    boto3 = pytest.importorskip("boto3")
    from botocore.stub import Stubber

    session = boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    clients = {n: session.client(n) for n in ("autoscaling", "elbv2", "rds", "backup", "s3")}
    stubs = {n: Stubber(c) for n, c in clients.items()}
    plan = FINAL["BackupPlans"][0]
    pid, tg = plan["BackupPlanId"], FINAL["AutoScalingGroups"][0]["TargetGroupARNs"]
    lb_arn = "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/app-alb/0123456789abcdef"
    asg = {**FINAL["AutoScalingGroups"][0], "DefaultCooldown": 300, "CreatedTime": datetime.datetime(2026, 11, 28)}

    stubs["autoscaling"].add_response("describe_auto_scaling_groups", {"AutoScalingGroups": [asg]},
                                      {"AutoScalingGroupNames": ["app-asg"]})
    stubs["elbv2"].add_response("describe_target_groups", {"TargetGroups": [{"LoadBalancerArns": [lb_arn]}]},
                                {"TargetGroupArns": tg})
    stubs["elbv2"].add_response("describe_load_balancers", {"LoadBalancers": FINAL["LoadBalancers"]},
                                {"LoadBalancerArns": [lb_arn]})
    stubs["backup"].add_response("get_backup_plan", {"BackupPlan": plan["BackupPlan"]}, {"BackupPlanId": pid})
    stubs["backup"].add_response("list_backup_selections",
                                 {"BackupSelectionsList": [{"SelectionId": f"s{i}"} for i in range(2)]},
                                 {"BackupPlanId": pid})
    for i, sel in enumerate(plan["Selections"]):
        stubs["backup"].add_response("get_backup_selection", {"BackupSelection": sel},
                                     {"BackupPlanId": pid, "SelectionId": f"s{i}"})
    stubs["backup"].add_response("describe_backup_vault", {"BackupVaultName": "app-backup-vault", "Locked": False},
                                 {"BackupVaultName": "app-backup-vault"})
    stubs["rds"].add_response("describe_db_clusters", {"DBClusters": FINAL["DBClusters"]}, {})
    stubs["rds"].add_response("describe_db_instances", {"DBInstances": FINAL["DBInstances"]}, {})
    for bucket in sorted(FINAL["S3Versioning"]):
        stubs["s3"].add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": bucket})

    class Session:
        def client(self, name):
            return clients[name]

    for s in stubs.values():
        s.activate()
    snap = ra.collect(Session(), ["app-asg"], [pid], extra_arns=[RESOURCE_BUCKET])
    for s in stubs.values():
        s.assert_no_pending_responses()
    assert codes(ra.audit(snap, rpo_hours=12)) == codes(ra.audit(FINAL, rpo_hours=12))
    json.dumps(snap, default=str)  # what --save writes: datetimes become strings


def test_collect_rejects_unknown_asg_and_skips_empty_calls():
    boto3 = pytest.importorskip("boto3")
    from botocore.stub import Stubber

    session = boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    asg = session.client("autoscaling")
    stub = Stubber(asg)
    stub.add_response("describe_auto_scaling_groups", {"AutoScalingGroups": []}, {"AutoScalingGroupNames": ["typo"]})
    stub.activate()

    class Session:
        def client(self, name):
            return asg if name == "autoscaling" else session.client(name)
    with pytest.raises(ValueError, match="not found: typo"):
        ra.collect(Session(), ["typo"], [])


def test_load_balancers_are_described_in_chunks_of_20():
    lb_arns = [f"arn:lb/{i:02d}" for i in range(45)]
    calls = []

    class Elb:
        def describe_target_groups(self, TargetGroupArns):
            return {"TargetGroups": [{"LoadBalancerArns": lb_arns}]}

        def describe_load_balancers(self, LoadBalancerArns):
            calls.append(len(LoadBalancerArns))
            return {"LoadBalancers": [{"LoadBalancerArn": a} for a in LoadBalancerArns]}
    lbs = ra._load_balancers(Elb(), [{"TargetGroupARNs": ["arn:tg/1"]}])
    assert calls == [20, 20, 5] and len(lbs) == 45


def test_collect_without_asgs_makes_no_asg_or_elb_calls():
    class Recorder:
        def __init__(self):
            self.calls = []

        def can_paginate(self, op):
            return False

        def __getattr__(self, op):
            def call(**kw):
                self.calls.append(op)
                return {"DBClusters": [], "DBInstances": []}
            return call
    clients = {n: Recorder() for n in ("autoscaling", "elbv2", "rds", "backup", "s3")}

    class Session:
        def client(self, name):
            return clients[name]
    snap = ra.collect(Session(), [], [])
    assert clients["autoscaling"].calls == [] and clients["elbv2"].calls == []
    assert snap["AutoScalingGroups"] == [] and snap["LoadBalancers"] == []


# ---------------------------------------------------------------- review fixes: nothing checked must not read as clean

def test_vault_missing_from_the_snapshot_is_a_warning():
    snap = copy.deepcopy(FINAL)
    snap["BackupVaults"] = []
    found = ra.audit(snap)
    assert [f.resource for f in found if f.code == "backup.vault_unknown"] == ["app-backup-vault"]
    assert "backup.vault_unlocked" not in {f.code for f in found}


@pytest.mark.parametrize("flag", [["--rpo-hours", "0"], ["--rpo-hours", "-1"], ["--min-retention-days", "0"],
                                  ["--min-instances", "0"]])
def test_zero_or_negative_thresholds_are_bad_arguments(capsys, flag):
    assert run(capsys, str(FINAL_PATH), *flag)[0] == 2  # 0 would silently skip the check


# ---------------------------------------------------------------- end to end: CLI subprocess, and moto for --live

import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

SCRIPT = Path(__file__).with_name("resilience_audit.py")
FIX = Path("fixtures") / "resilience_audit"  # relative to cwd = the scripts folder


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, timeout=120)


def test_e2e_fixture_pass_fail_and_bad_input():
    snap = FIX / "workload_snapshot.json"
    r = cli(snap, "--rpo-hours", "12", "--min-retention-days", "35", "--require", DDB_TABLE)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "21 h apart" in r.stdout and "backup.not_covered" in r.stdout and "2 error(s), 4 warning(s)" in r.stdout
    r = cli(snap, "--rpo-hours", "21")
    assert r.returncode == 0 and "0 error(s)" in r.stdout, r.stdout + r.stderr
    assert cli(snap, "--strict").returncode == 1
    r = cli(FIX / "not_a_snapshot.json")
    assert r.returncode == 2 and "snapshot must be a JSON object" in r.stderr
    assert cli(snap, "--rpo-hours", "0").returncode == 2


@pytest.fixture
def aws(monkeypatch):
    pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3


def _workload(boto3, min_size, health, replica):
    """VPC with two AZs, an ALB with a target group, an ASG behind it, and an Aurora cluster."""
    ec2, elb = boto3.client("ec2", region_name="us-east-1"), boto3.client("elbv2", region_name="us-east-1")
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"us-east-1{az}")
               ["Subnet"]["SubnetId"] for i, az in ((1, "a"), (2, "b"))]
    lb = elb.create_load_balancer(Name="app-alb", Subnets=subnets)["LoadBalancers"][0]["LoadBalancerArn"]
    tg = elb.create_target_group(Name="app-tg", Protocol="HTTP", Port=80, VpcId=vpc)["TargetGroups"][0]["TargetGroupArn"]
    elb.create_listener(LoadBalancerArn=lb, Protocol="HTTP", Port=80,
                        DefaultActions=[{"Type": "forward", "TargetGroupArn": tg}])
    lt = ec2.create_launch_template(LaunchTemplateName="app-lt", LaunchTemplateData={
        "ImageId": "ami-12c6146b", "InstanceType": "t3.micro"})["LaunchTemplate"]["LaunchTemplateId"]
    boto3.client("autoscaling", region_name="us-east-1").create_auto_scaling_group(
        AutoScalingGroupName="app-asg", LaunchTemplate={"LaunchTemplateId": lt}, MinSize=min_size, MaxSize=4,
        DesiredCapacity=min_size, VPCZoneIdentifier=",".join(subnets), TargetGroupARNs=[tg], HealthCheckType=health)
    rds = boto3.client("rds", region_name="us-east-1")
    rds.create_db_cluster(DBClusterIdentifier="app-db", Engine="aurora-mysql", MasterUsername="admin",
                          MasterUserPassword="example-password-1")
    for name, az in (("app-db-writer", "us-east-1a"), ("app-db-reader", "us-east-1b"))[:2 if replica else 1]:
        rds.create_db_instance(DBInstanceIdentifier=name, DBClusterIdentifier="app-db", Engine="aurora-mysql",
                               DBInstanceClass="db.t3.medium", AvailabilityZone=az)
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="example-bucket")
    s3.put_bucket_versioning(Bucket="example-bucket", VersioningConfiguration={"Status": "Suspended"})


def test_moto_live_finds_single_points_of_failure(aws, capsys, tmp_path):
    _workload(aws, min_size=1, health="EC2", replica=False)
    saved = tmp_path / "snap.json"
    rc = ra.main(["--live", "--region", "us-east-1", "--asg", "app-asg", "--require", "arn:aws:s3:::example-bucket",
                  "--save", str(saved), "--json"])
    found = {(f["level"], f["code"]) for f in json.loads(capsys.readouterr().out)}
    assert rc == 1
    assert {("error", "asg.min_capacity"), ("warn", "asg.ec2_health_only"), ("error", "rds.no_replica"),
            ("error", "backup.not_covered")} <= found, found
    assert ("error", "asg.single_az") not in found and ("error", "elb.single_az") not in found
    snap = json.loads(saved.read_text(encoding="utf-8"))
    assert snap["S3Versioning"] == {"example-bucket": "Suspended"} and len(snap["LoadBalancers"]) == 1
    assert ra.main([str(saved)]) == 1  # the saved snapshot audits the same offline


def test_moto_live_clean_workload_and_unknown_group(aws, capsys):
    _workload(aws, min_size=2, health="ELB", replica=True)
    assert ra.main(["--live", "--region", "us-east-1", "--asg", "app-asg"]) == 0, capsys.readouterr().out
    assert ra.main(["--live", "--region", "us-east-1", "--asg", "typo-asg"]) == 2  # not found: the tool can't run


# ---------------------------------------------------------------- review round: fail closed when nothing was checked

def test_thresholds_without_any_backup_plan_fail_closed():
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"] = []
    errors = {f.code: f.message for f in ra.audit(snap, rpo_hours=12, min_retention_days=35) if f.level == "error"}
    assert "no backup plans" in errors["backup.rpo"] and "no backup plans" in errors["backup.retention_short"]
    assert not {f.code for f in ra.audit(snap) if f.code.startswith("backup.")}  # no threshold asked: nothing to report


@pytest.mark.parametrize("pattern", ["arn:aws:s3:::*", "*", "arn:aws:s3:::logs-*"])
def test_wildcard_s3_selection_warns_that_versioning_was_not_checked(pattern):
    snap = copy.deepcopy(FINAL)
    snap["BackupPlans"][0]["Selections"][1]["Resources"] = [pattern]
    found = ra.audit(snap)
    assert any(f.code == "backup.s3_versioning_unknown" and pattern in f.resource for f in found), found


def test_cluster_with_unknown_instance_zones_warns():
    snap = copy.deepcopy(FINAL)
    snap["DBInstances"] = snap["DBInstances"][:1]  # the reader's AZ is unknown
    assert ("warn", "rds.az_unknown") in codes(ra.audit(snap))
