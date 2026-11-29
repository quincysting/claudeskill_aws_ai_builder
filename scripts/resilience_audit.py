"""Resilience audit for an ALB + EC2 Auto Scaling + Aurora + AWS Backup workload.

Checks the usual single points of failure and backup gaps: a single instance or a single AZ behind the load
balancer, an Aurora cluster with no replica in another AZ, a backup schedule that can't meet the RPO once the
start window and daylight saving are counted, short retention, no copy or Vault Lock, S3 buckets AWS Backup
can't protect (versioning off), and resources no backup selection covers.

- `audit(snapshot, rpo_hours, min_retention_days, min_instances, required)`: list of Finding(level, code,
  resource, message), level "error" or "warn".
- `fire_minutes(expr, tz)`: every scheduled start of a cron()/rate() expression in 2026-2029, in the rule's
  time zone (a local time that doesn't exist on the spring-forward day is skipped; an ambiguous one runs at
  its second occurrence).
- `apply_overlap_rule(...)` + `worst_gap_hours(...)`: the plan's worst time between recovery points, with
  each rule's start window and AWS Backup's overlapping-windows rule (the longer retention runs).
- `collect(session, asg_names, plan_ids, extra_arns)`: read-only snapshot through an injected boto3 session.

SNAPSHOT is boto3 response data under the API key names (AutoScalingGroups, LoadBalancers, DBClusters,
DBInstances, BackupVaults, BackupPlans[+Selections], S3Versioning); see fixtures/resilience_audit/.

    python resilience_audit.py fixtures/resilience_audit/workload_snapshot.json --rpo-hours 12 \\
        --min-retention-days 35 --require arn:aws:dynamodb:us-east-1:111122223333:table/app-table
    python resilience_audit.py --live --region us-east-1 --asg app-asg --plan-id PLAN_ID --rpo-hours 12 \\
        --save snapshot.json

--live needs at least one --asg or --plan-id, and uses only Describe, Get and List calls: autoscaling
DescribeAutoScalingGroups; elasticloadbalancing DescribeTargetGroups, DescribeLoadBalancers; rds
DescribeDBClusters, DescribeDBInstances; backup GetBackupPlan, ListBackupSelections, GetBackupSelection,
DescribeBackupVault; s3 GetBucketVersioning.
Exit codes: 0 no errors, 1 errors (or warnings with --strict), 2 bad arguments, bad input or a failed AWS call.
Python 3.10+, standard library; on Windows also `pip install tzdata` (no system time-zone database, so every
non-UTC rule is "unparsed" and --rpo-hours fails closed); boto3 for --live.
Test: python -m pytest -q test_resilience_audit.py
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections.abc import Sequence
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from fnmatch import fnmatchcase
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DOW = {"SUN": 1, "MON": 2, "TUE": 3, "WED": 4, "THU": 5, "FRI": 6, "SAT": 7}
MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
# ponytail: schedules are simulated over a fixed 4-year window (includes the 2028 leap day) so results are
# reproducible; a cron limited to years outside 2026-2029 reports "no runs".
HORIZON_START, HORIZON_DAYS = date(2026, 1, 1), 1461
DEFAULT_START_WINDOW_MIN = 480  # AWS Backup's default: a job may start up to 8 h after its scheduled time
LIST_KEYS = ("AutoScalingGroups", "LoadBalancers", "DBClusters", "DBInstances", "BackupVaults", "BackupPlans")


@dataclass(frozen=True)
class Finding:
    level: str  # "error" | "warn"
    code: str
    resource: str
    message: str


# ---------------------------------------------------------------- schedules

def _expand(field: str, lo: int, hi: int, names: dict | None = None) -> set[int] | None:
    """One cron field -> set of values; None for '*' / '?'. Supports lists, ranges, steps and names."""
    if field in ("*", "?"):
        return None
    out: set[int] = set()
    for part in field.split(","):
        base, _, step_txt = part.partition("/")
        step = int(step_txt) if step_txt.isdigit() else -1 if step_txt else 1
        if step < 1:
            raise ValueError(f"bad step in {field!r}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = _num(a, names), _num(b, names)
        else:
            start = _num(base, names)
            end = hi if step_txt else start
        if not lo <= start <= end <= hi:
            raise ValueError(f"value out of range in {field!r}")
        out.update(range(start, end + 1, step))
    return out


def _num(token: str, names: dict | None) -> int:
    if names and token.upper() in names:
        return names[token.upper()]
    if not token.isdigit():  # L, W, # and other Quartz extras are not supported
        raise ValueError(f"unsupported cron token {token!r}")
    return int(token)


def _zone(tz: str | None):
    try:
        return timezone.utc if tz in (None, "", "UTC", "Etc/UTC") else ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown time zone {tz!r}") from exc


def _epoch_min(dt: datetime) -> int:
    return int(dt.timestamp() // 60)


def fire_minutes(expr: str, tz: str | None = "UTC") -> list[int]:
    """Scheduled start times of an AWS cron()/rate() expression, as UTC epoch minutes, over the horizon.

    Days around the horizon edges are included so that the horizon itself has no artificial gaps; days on which
    the zone's UTC offset changes (DST) convert every run separately.
    """
    expr = expr.strip()
    start = datetime.combine(HORIZON_START, time(), tzinfo=timezone.utc)
    m = re.fullmatch(r"rate\((\d+)\s+(minute|minutes|hour|hours|day|days)\)", expr)
    if m:
        step = int(m.group(1)) * {"m": 1, "h": 60, "d": 1440}[m.group(2)[0]]
        if step < 1:
            raise ValueError("rate must be >= 1")
        return list(range(_epoch_min(start), _epoch_min(start) + HORIZON_DAYS * 1440 + step, step))
    m = re.fullmatch(r"cron\((.+)\)", expr)
    fields = m.group(1).split() if m else []
    if len(fields) != 6:
        raise ValueError(f"not an AWS cron(min hour dom month dow year) or rate() expression: {expr!r}")
    minutes, hours = _expand(fields[0], 0, 59), _expand(fields[1], 0, 23)
    doms, months = _expand(fields[2], 1, 31), _expand(fields[3], 1, 12, MONTHS)
    dows, years = _expand(fields[4], 1, 7, DOW), _expand(fields[5], 1970, 2199)
    intra = sorted(h * 60 + mi for h in (hours or range(24)) for mi in (minutes or range(60)))
    zone, out = _zone(tz), []
    for i in range(-1, HORIZON_DAYS + 2):
        day = HORIZON_START + timedelta(days=i)
        if not ((doms is None or day.day in doms) and (months is None or day.month in months)
                and (dows is None or day.isoweekday() % 7 + 1 in dows) and (years is None or day.year in years)):
            continue
        midnight = datetime.combine(day, time(), tzinfo=zone)
        if midnight.utcoffset() == datetime.combine(day + timedelta(days=1), time(), tzinfo=zone).utcoffset():
            base = _epoch_min(midnight)
            out.extend(base + x for x in intra)
        else:  # DST change today. AWS (EventBridge Scheduler rules): a local time that doesn't exist is skipped,
            for x in intra:  # an ambiguous one runs once, at its second occurrence (fold=1).
                local = datetime.combine(day, time()) + timedelta(minutes=x)
                if local.replace(tzinfo=zone).astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != local:
                    continue
                out.append(_epoch_min(local.replace(tzinfo=zone, fold=1)))
    return out


def apply_overlap_rule(rule_runs: list[list[tuple[int, int, float]]]) -> list[tuple[int, int]]:
    """AWS Backup: when start windows of different rules overlap, only the job with the longer retention runs.

    rule_runs = one list per rule of (scheduled start, window, retention days); returns the runs that remain.
    ponytail: equal retention keeps both (AWS doesn't say which wins); windows/retention are constant per rule.
    """
    rules = [(sorted(t for t, _, _ in runs), runs[0][1], runs[0][2]) for runs in rule_runs if runs]
    kept = []
    for i, (starts, w, r) in enumerate(rules):
        others = [(s, wq) for j, (s, wq, rq) in enumerate(rules) if j != i and rq > r]
        for t in starts:
            # another rule's job q overlaps [t, t + w) when t - wq < q < t + w
            if not any((k := bisect_right(s, t - wq)) < len(s) and s[k] < t + w for s, wq in others):
                kept.append((t, w))
    return kept


def worst_gap_hours(points: Sequence[tuple]) -> float:
    """Worst time between recovery points. points = (scheduled start, start window, ...), both in minutes.

    A job may start anywhere in its window, so the worst gap is: previous job starts on time, next one starts at
    the end of its window. The horizon edges count too, so a schedule that stops firing shows a huge gap.
    """
    lo = _epoch_min(datetime.combine(HORIZON_START, time(), tzinfo=timezone.utc))
    hi = lo + HORIZON_DAYS * 1440
    pts = sorted((p[0], p[1]) for p in points if lo <= p[0] <= hi)
    if not pts:
        raise ValueError("no scheduled runs in 2026-2029")
    gaps = [pts[0][0] + pts[0][1] - lo, hi - pts[-1][0]]
    gaps += [b + wb - a for (a, _), (b, wb) in zip(pts, pts[1:])]
    return max(gaps) / 60


def interval_hours(expr: str, tz: str | None = "UTC") -> float:
    """Worst-case hours between two scheduled starts of one expression (no start window)."""
    return worst_gap_hours([(t, 0) for t in fire_minutes(expr, tz)])


# ---------------------------------------------------------------- compute and database checks

def audit_compute(snap: dict, min_instances: int) -> list[Finding]:
    out = []
    for g in snap.get("AutoScalingGroups", []):
        name = g["AutoScalingGroupName"]
        if g.get("MinSize", 0) < min_instances:
            out.append(Finding("error", "asg.min_capacity", name,
                               f"MinSize {g.get('MinSize')} < {min_instances}: scale-in or a failure can leave "
                               "fewer instances than the availability target"))
        if len(set(g.get("AvailabilityZones") or [])) < 2:
            out.append(Finding("error", "asg.single_az", name, "instances can launch in only one AZ"))
        if not (g.get("TargetGroupARNs") or g.get("LoadBalancerNames")):
            out.append(Finding("warn", "asg.no_load_balancer", name, "not attached to a load balancer"))
        elif "ELB" not in str(g.get("HealthCheckType") or "EC2").split(","):
            out.append(Finding("warn", "asg.ec2_health_only", name,
                               "no ELB health checks: an instance whose app is down but whose VM is fine is "
                               "never replaced"))
    for lb in snap.get("LoadBalancers", []):
        if len(lb.get("AvailabilityZones") or []) < 2:
            out.append(Finding("error", "elb.single_az", lb["LoadBalancerName"], "load balancer is in one AZ"))
    return out


def audit_databases(snap: dict) -> list[Finding]:
    out = []
    az_of = {i["DBInstanceIdentifier"]: i.get("AvailabilityZone") for i in snap.get("DBInstances", [])}
    for c in snap.get("DBClusters", []):
        name, members = c["DBClusterIdentifier"], c.get("DBClusterMembers", [])
        if len(members) < 2:
            out.append(Finding("error", "rds.no_replica", name,
                               "only a writer: a failure means waiting for a new instance instead of a "
                               "failover to a replica"))
            continue
        zones = [az_of.get(m["DBInstanceIdentifier"]) for m in members]
        if None in zones:  # unknown is not the same as spread out
            out.append(Finding("warn", "rds.az_unknown", name, "the AZ of some cluster members isn't in the snapshot "
                                                               "(DBInstances); single-AZ not checked"))
        elif len(set(zones)) < 2:
            out.append(Finding("error", "rds.single_az", name, f"all instances in {zones[0]}"))
    return out


# ---------------------------------------------------------------- backup checks

def selects(sel: dict, arn: str) -> bool | None:
    """Does a backup selection include this ARN? True / False, or None when tags/conditions decide.

    AWS: Resources OR ListOfTags, minus NotResources, AND Conditions.
    """
    if any(fnmatchcase(arn, p) for p in sel.get("NotResources") or []):
        return False
    conds = sel.get("Conditions") or {}
    if any(fnmatchcase(arn, p) for p in sel.get("Resources") or []):
        return None if any(conds.get(k) for k in conds) else True
    return None if sel.get("ListOfTags") else False


def _all_instances(pattern: str) -> bool:
    return pattern == "*" or pattern.startswith("arn:aws:ec2:") and (
        pattern.endswith(":*") or pattern.endswith("instance/*") or pattern.endswith("instance/"))


def _retention(rule: dict) -> float:
    keep = (rule.get("Lifecycle") or {}).get("DeleteAfterDays")
    return float("inf") if keep is None else float(keep)


def _rule_findings(plan_name: str, rule: dict, min_retention_days: int | None):
    """Findings for one rule, plus its runs as (start, window, retention), or None if the schedule is unusable."""
    out, rid = [], f"{plan_name}/{rule.get('RuleName')}"
    try:
        window = int(rule.get("StartWindowMinutes") or DEFAULT_START_WINDOW_MIN)
        if window < 60:
            raise ValueError(f"StartWindowMinutes {window} < 60 (the AWS minimum)")
        runs = [(t, window, _retention(rule)) for t in fire_minutes(str(rule["ScheduleExpression"]),
                                                                    rule.get("ScheduleExpressionTimezone"))]
        worst_gap_hours(runs)  # raises if no run falls inside the horizon
    except (KeyError, ValueError) as exc:
        runs = None
        out.append(Finding("warn", "backup.schedule_unparsed", rid, str(exc)))
    keep = (rule.get("Lifecycle") or {}).get("DeleteAfterDays")
    if keep is None:
        out.append(Finding("warn", "backup.retention_unbounded", rid, "recovery points are never deleted"))
    elif min_retention_days and keep < min_retention_days:
        out.append(Finding("error", "backup.retention_short", rid,
                           f"kept {keep} days < required {min_retention_days}"))
    if not rule.get("CopyActions"):
        out.append(Finding("warn", "backup.no_copy", rid,
                           "no copy to another Region/account: losing the Region or the account loses the backups"))
    return out, runs


def _as_utc(value) -> datetime | None:
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _vault_findings(vaults: dict, used: set[str], now: datetime | None = None) -> list[Finding]:
    now, out = now or datetime.now(timezone.utc), []
    for name in sorted(n for n in used if n and n not in vaults):  # unknown is not the same as locked
        out.append(Finding("warn", "backup.vault_unknown", name, "vault not in the snapshot; Vault Lock not checked"))
    for name in sorted(n for n in used if n in vaults):
        vault = vaults[name]
        lock_date = _as_utc(vault.get("LockDate"))
        if not vault.get("Locked"):
            out.append(Finding("warn", "backup.vault_unlocked", name,
                               "no Vault Lock: an admin (or attacker) can delete recovery points"))
        elif lock_date is None:
            out.append(Finding("warn", "backup.vault_governance", name,
                               "Vault Lock in governance mode: users with permission can still remove it"))
        elif lock_date > now:
            out.append(Finding("warn", "backup.vault_lock_grace", name,
                               f"compliance lock still in its grace period until {lock_date:%Y-%m-%d %H:%M} UTC; "
                               "it can be removed until then"))
    return out


def _pitr_only(plan: dict) -> bool:
    """True if every selected resource supports continuous backup (Aurora/RDS, S3) and no tags pull in others."""
    sels = plan.get("Selections") or []
    return bool(sels) and all(not s.get("ListOfTags") and s.get("Resources") and all(
        r.startswith(("arn:aws:rds:", "arn:aws:s3:::")) for r in s["Resources"]) for s in sels)


def _rpo_findings(name: str, plan: dict, rule_runs: list, unusable: list[str], rpo_hours: float) -> list[Finding]:
    if unusable:  # fail closed: a compliance check must not pass on a schedule it could not evaluate
        return [Finding("error", "backup.rpo", name, f"RPO {rpo_hours:g} h not verifiable: schedule of "
                                                     f"{', '.join(map(str, unusable))} could not be evaluated")]
    if not rule_runs:
        return []
    worst = worst_gap_hours(apply_overlap_rule(rule_runs))
    if worst <= rpo_hours:
        return []
    rules = (plan.get("BackupPlan") or {}).get("Rules") or []
    note = ""
    if any(r.get("EnableContinuousBackup") for r in rules):
        if _pitr_only(plan):
            return []  # point-in-time recovery: RPO of minutes for Aurora/RDS and S3
        note = "; continuous backup covers only Aurora/RDS/S3, the other selected resources follow the schedule"
    return [Finding("error", "backup.rpo", name, f"recovery points can be {worst:g} h apart (schedule + start "
                                                f"window, overlapping rules merged) > RPO {rpo_hours:g} h{note}")]


def _plan_findings(plan: dict, rpo_hours: float | None, min_retention_days: int | None):
    """Findings for one plan; also returns the vault names its rules use."""
    body = plan.get("BackupPlan") or {}
    name = body.get("BackupPlanName") or plan.get("BackupPlanId", "?")
    rules = body.get("Rules") or []
    out = [] if rules else [Finding("error", "backup.no_rules", name, "plan has no rules")]
    rule_runs, unusable = [], []
    for rule in rules:
        found, runs = _rule_findings(name, rule, min_retention_days)
        out += found
        if runs is None:
            unusable.append(rule.get("RuleName"))
        else:
            rule_runs.append(runs)
    if rpo_hours:
        out += _rpo_findings(name, plan, rule_runs, unusable, rpo_hours)
    if not plan.get("Selections"):
        out.append(Finding("error", "backup.no_selection", name, "no resources assigned"))
    for sel in plan.get("Selections") or []:
        conds = sel.get("Conditions") or {}
        narrowed = any(conds.get(k) for k in conds) or any(
            "instance/" in n or n == "*" for n in sel.get("NotResources") or [])
        if not narrowed and any(_all_instances(r) for r in sel.get("Resources") or []):
            out.append(Finding("warn", "backup.ec2_wildcard", f"{name}/{sel.get('SelectionName')}",
                               "backs up every EC2 instance, Auto Scaling ones included; those are rebuilt from "
                               "the launch template, so their backups cost money without being the recovery path"))
    return out, {r.get("TargetBackupVaultName") for r in rules}


def _s3_findings(selections: list[dict], versioning: dict, required: list[str]) -> list[Finding]:
    """Every bucket a selection definitely includes must have versioning Enabled."""
    named = {a.split(":::", 1)[1] for s in selections for a in s.get("Resources") or []
             if a.startswith("arn:aws:s3:::") and "*" not in a}
    named |= {a.split(":::", 1)[1] for a in required if a.startswith("arn:aws:s3:::")}
    out = [Finding("warn", "backup.s3_versioning_unknown", f"{s.get('SelectionName')}: {a}",
                   "buckets selected by a wildcard aren't checked for versioning; list them with --require")
           for s in selections for a in s.get("Resources") or []
           if a == "*" or (a.startswith("arn:aws:s3:::") and "*" in a)]
    for bucket in sorted(named | set(versioning)):
        if not any(selects(s, f"arn:aws:s3:::{bucket}") for s in selections):
            continue
        state = versioning.get(bucket)
        if state is None:
            out.append(Finding("warn", "backup.s3_versioning_unknown", bucket, "versioning state not in the snapshot"))
        elif state != "Enabled":
            out.append(Finding("error", "backup.s3_unversioned", bucket,
                               f"versioning is {state or 'off'}; AWS Backup for S3 needs it Enabled"))
    return out


def audit_backups(snap: dict, rpo_hours: float | None, min_retention_days: int | None,
                  required: list[str], now: datetime | None = None) -> list[Finding]:
    out: list[Finding] = []
    if not snap.get("BackupPlans"):  # fail closed: a threshold with no plan to check is not met
        if rpo_hours:
            out.append(Finding("error", "backup.rpo", "-", f"RPO {rpo_hours:g} h not verifiable: no backup plans "
                                                           "in the snapshot (pass --plan-id with --live)"))
        if min_retention_days:
            out.append(Finding("error", "backup.retention_short", "-", f"retention of {min_retention_days} days not "
                                                                       "verifiable: no backup plans in the snapshot"))
    used_vaults: set[str] = set()
    for plan in snap.get("BackupPlans", []):
        found, vaults = _plan_findings(plan, rpo_hours, min_retention_days)
        out += found
        used_vaults |= vaults
    out += _vault_findings({v["BackupVaultName"]: v for v in snap.get("BackupVaults", [])}, used_vaults, now)
    selections = [s for p in snap.get("BackupPlans", []) for s in p.get("Selections") or []]
    out += _s3_findings(selections, snap.get("S3Versioning") or {}, required)
    for arn in required:
        verdicts = [selects(s, arn) for s in selections]
        if True in verdicts:
            continue
        if None in verdicts:
            out.append(Finding("warn", "backup.coverage_unknown", arn,
                               "only tag/condition-based selections could include it; check the resource's tags"))
        else:
            out.append(Finding("error", "backup.not_covered", arn, "no backup plan selection includes it"))
    return out


def check_shape(snap: object) -> dict:
    """Reject snapshots whose top-level types would make the checks crash or silently skip."""
    if not isinstance(snap, dict):
        raise ValueError("snapshot must be a JSON object")
    for key in LIST_KEYS:
        value = snap.get(key, [])
        if not isinstance(value, list) or not all(isinstance(i, dict) for i in value):
            raise ValueError(f"{key} must be a list of objects")
    if not isinstance(snap.get("S3Versioning", {}), dict):
        raise ValueError("S3Versioning must be an object of bucket -> status")
    for plan in snap.get("BackupPlans", []):
        body = plan.get("BackupPlan")
        if not (isinstance(body, dict) and isinstance(body.get("Rules", []), list)
                and isinstance(plan.get("Selections", []), list)):
            raise ValueError(f"BackupPlans[{plan.get('BackupPlanId', '?')}]: needs a BackupPlan object with a "
                             "Rules list, and Selections must be a list")
    return snap


def audit(snap: object, rpo_hours: float | None = None, min_retention_days: int | None = None,
          min_instances: int = 2, required: list[str] | None = None) -> list[Finding]:
    data = check_shape(snap)
    if not any(data.get(k) for k in ("AutoScalingGroups", "LoadBalancers", "DBClusters", "BackupPlans")):
        return [Finding("error", "snapshot.empty", "-", "nothing to audit: no ASGs, load balancers, clusters or plans")]
    return (audit_compute(data, min_instances) + audit_databases(data)
            + audit_backups(data, rpo_hours, min_retention_days, required or []))


# ---------------------------------------------------------------- live collection (read-only)

def _all(client, op: str, key: str, **kw) -> list:
    if client.can_paginate(op):
        return [item for page in client.get_paginator(op).paginate(**kw) for item in page.get(key, [])]
    return getattr(client, op)(**kw).get(key, [])


def _plan(backup, plan_id: str) -> dict:
    plan = backup.get_backup_plan(BackupPlanId=plan_id)
    sels = _all(backup, "list_backup_selections", "BackupSelectionsList", BackupPlanId=plan_id)
    return {"BackupPlanId": plan_id, "BackupPlan": plan["BackupPlan"],
            "Selections": [backup.get_backup_selection(BackupPlanId=plan_id, SelectionId=s["SelectionId"])
                           ["BackupSelection"] for s in sels]}


def _load_balancers(elb, groups: list[dict]) -> list[dict]:
    tg_arns = sorted({a for g in groups for a in g.get("TargetGroupARNs", [])})
    tgs = elb.describe_target_groups(TargetGroupArns=tg_arns)["TargetGroups"] if tg_arns else []
    lb_arns = sorted({a for tg in tgs for a in tg.get("LoadBalancerArns", [])})
    return [lb for i in range(0, len(lb_arns), 20)  # DescribeLoadBalancers takes at most 20 ARNs
            for lb in elb.describe_load_balancers(LoadBalancerArns=lb_arns[i:i + 20])["LoadBalancers"]]


def collect(session, asg_names: list[str], plan_ids: list[str],
            extra_arns: tuple[str, ...] | list[str] = ()) -> dict:
    """Snapshot of the named ASGs (+ their load balancers), all Aurora/RDS clusters and the named backup plans."""
    asg, elb, rds = (session.client(n) for n in ("autoscaling", "elbv2", "rds"))
    backup, s3 = session.client("backup"), session.client("s3")
    groups = _all(asg, "describe_auto_scaling_groups", "AutoScalingGroups",
                  AutoScalingGroupNames=asg_names) if asg_names else []
    missing = sorted(set(asg_names) - {g["AutoScalingGroupName"] for g in groups})
    if missing:
        raise ValueError(f"Auto Scaling group(s) not found: {', '.join(missing)}")
    plans = [_plan(backup, pid) for pid in plan_ids]
    vault_names = sorted({r["TargetBackupVaultName"] for p in plans for r in p["BackupPlan"].get("Rules", [])})
    arns = [a for p in plans for s in p["Selections"] for a in s.get("Resources", [])] + list(extra_arns)
    buckets = sorted({a.split(":::", 1)[1] for a in arns if a.startswith("arn:aws:s3:::") and "*" not in a})
    return {
        "AutoScalingGroups": groups,
        "LoadBalancers": _load_balancers(elb, groups),
        "DBClusters": _all(rds, "describe_db_clusters", "DBClusters"),
        "DBInstances": _all(rds, "describe_db_instances", "DBInstances"),
        "BackupVaults": [backup.describe_backup_vault(BackupVaultName=n) for n in vault_names],
        "BackupPlans": plans,
        "S3Versioning": {b: s3.get_bucket_versioning(Bucket=b).get("Status", "") for b in buckets},
    }


# ---------------------------------------------------------------- CLI

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("snapshot", nargs="?", help="snapshot JSON (omit with --live)")
    p.add_argument("--live", action="store_true", help="collect the snapshot with boto3")
    p.add_argument("--region")
    p.add_argument("--asg", action="append", default=[], help="Auto Scaling group name (repeatable)")
    p.add_argument("--plan-id", action="append", default=[], help="AWS Backup plan ID (repeatable)")
    p.add_argument("--save", help="with --live: write the collected snapshot here")
    p.add_argument("--rpo-hours", type=float, help="error if recovery points can be further apart than this")
    p.add_argument("--min-retention-days", type=int, help="error if a rule keeps backups for less")
    p.add_argument("--min-instances", type=int, default=2, help="minimum ASG MinSize (default 2)")
    p.add_argument("--require", action="append", default=[], metavar="ARN",
                   help="resource ARN that some backup selection must cover (repeatable)")
    p.add_argument("--strict", action="store_true", help="warnings also fail (exit 1)")
    p.add_argument("--json", action="store_true", help="print findings as JSON")
    return p


def _load_snapshot(args) -> dict:
    if any(v is not None and v <= 0 for v in (args.rpo_hours, args.min_retention_days)) or args.min_instances < 1:
        raise ValueError("--rpo-hours, --min-retention-days and --min-instances must be > 0")  # 0 would skip a check
    if args.live == bool(args.snapshot):
        raise ValueError("give a snapshot file or --live, not both or neither")
    if args.save and not args.live:
        raise ValueError("--save only works with --live")
    if not args.live:
        with open(args.snapshot, encoding="utf-8-sig") as fh:
            return check_shape(json.load(fh))
    if not (args.asg or args.plan_id):
        raise ValueError("--live needs at least one --asg or --plan-id")
    import boto3  # only --live needs it

    snap = collect(boto3.Session(region_name=args.region), args.asg, args.plan_id, args.require)
    if args.save:
        with open(args.save, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, indent=2, default=str)
    return snap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        snap = _load_snapshot(args)
        findings = audit(snap, args.rpo_hours, args.min_retention_days, args.min_instances, args.require)
    except Exception as exc:  # bad file, AWS/credential errors, malformed data: never confuse with findings (1)
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.level.upper():5} {f.code:28} {f.resource}: {f.message}")
        errors = sum(f.level == "error" for f in findings)
        print(f"{errors} error(s), {len(findings) - errors} warning(s)")
    return 1 if any(f.level == "error" or args.strict for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
