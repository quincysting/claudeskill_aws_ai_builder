#!/usr/bin/env python3
"""Lint a Step Functions -> AWS Batch fan-out (Map + batch:submitJob) and size it before you run it.
For a Map that submits one Batch job per input chunk, where the Map's MaxConcurrency, not Batch, sets
the pace.

Catches the mistakes that only show up as a failed execution or a stuck queue:
- placeholders left in the definition (<JOB_QUEUE_ARN>, <JOB_DEFINITION_ARN>, ...);
- a Map iteration that reads `$.bucket_name` (or any field) the Map never passes in. Inside an iteration,
  `$` is only what ItemSelector (or the older Parameters) builds, so this fails at run time;
- a `"$.x"` value on a key without the `.$` suffix: Step Functions passes the literal string "$.x";
- `Ref::Name` placeholders in the job definition command with no matching Batch parameter, so the
  container receives the literal text "Ref::Name";
- ItemsPath that no earlier state writes; Tasks with no Retry; Map with no limit (MaxConcurrency 0/absent);
- a plan that cannot finish inside TimeoutSeconds, or a Map list near the 256 KiB state payload quota.

Functions:
- `lint_asl(asl)`: findings for the definition alone (JSONPath definitions; JSONata ones are skipped).
- `check_job_definition(asl, jd)`: `Ref::` placeholders in the command against each submitJob's Parameters.
- `plan(asl, items, chunk, job_minutes, max_vcpus)`: jobs, concurrency, waves and wall time for the first Map.
- `fetch_live(arn, region, session=None)`: read-only DescribeStateMachine + DescribeJobDefinitions; pass a fake
  session in tests.
- Findings are Finding(severity INFO|WARN|HIGH, check, where, message).

CLI:
  python sfn_batch_fanout_check.py --asl definition.json --job-definition jd.json \\
      --items 1001 --chunk-size 10 --job-minutes 2 --max-vcpus 512
  python sfn_batch_fanout_check.py --state-machine-arn arn:aws:states:us-east-1:111122223333:stateMachine:grid \\
      --region us-east-1 --items 1001 --json

  --asl                Amazon States Language (the console's Code tab, or describe-state-machine's definition)
  --job-definition     RegisterJobDefinition request, or describe-job-definitions output (newest ACTIVE revision)
  --items, --chunk-size  plan: N records split into ceil(N/K) jobs
  --job-minutes, --max-vcpus  plan: minutes per job, and the compute environment's maxvCpus
  --fail-on            lowest severity that fails the run (default HIGH)

Exit codes: 0 nothing at or above --fail-on; 1 findings at or above it; 2 bad arguments, unreadable input or a
failed AWS call. Python 3.10+, standard library; boto3 only for --state-machine-arn.
Test: python -m pytest -q test_sfn_batch_fanout_check.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import asdict, dataclass

SEVERITIES = ("INFO", "WARN", "HIGH")
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*>")
REF_RE = re.compile(r"Ref::([A-Za-z0-9_]+)")
PAYLOAD_LIMIT = 256 * 1024
INLINE_MAP_LIMIT = 40          # an inline Map runs up to 40 iterations at once, whatever MaxConcurrency says
DISTRIBUTED_MAP_DEFAULT = 10_000  # a Distributed Map without MaxConcurrency runs 10,000 child executions at once
BATCH_SUBMIT = ("arn:aws:states:::batch:submitJob", "arn:aws:states:::batch:submitJob.sync")


@dataclass(frozen=True)
class Finding:
    severity: str
    check: str
    where: str
    message: str


# ---------------------------------------------------------------- definition walking
PARALLEL = "parallel"          # parent marker: inside a Parallel branch the input context is not modelled


def walk_states(states: dict, prefix: str = "", start: str | None = None):
    """Yields (path, name, state, parent_map, is_first) for every state, descending into Map and Parallel.

    parent_map is the innermost enclosing Map (or PARALLEL / None); is_first is True for the StartAt state of that
    Map's iterator, the only state whose `$` is the ItemSelector/Parameters output."""
    for name, st in (states or {}).items():
        path = f"{prefix}{name}"
        yield path, name, st, None, name == start
        if st.get("Type") == "Map":
            proc = st.get("ItemProcessor") or st.get("Iterator") or {}
            for p, n, s, par, first in walk_states(proc.get("States") or {}, f"{path} > ", proc.get("StartAt")):
                yield (p, n, s, st, first) if par is None else (p, n, s, par, first)
        elif st.get("Type") == "Parallel":
            for i, branch in enumerate(st.get("Branches") or []):
                for p, n, s, par, first in walk_states(branch.get("States") or {}, f"{path}[{i}] > "):
                    yield p, n, s, (PARALLEL if par is None else par), first


def _path_refs(obj, key_path=""):
    """Yields (key_path, value, keyed) for '.$' keys (keyed=True) and for literal '$.' values on plain keys."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kp = f"{key_path}.{k}" if key_path else k
            if k.endswith(".$") and isinstance(v, str):
                yield kp, v, True
            elif isinstance(v, str) and (v.startswith("$.") or v.startswith("$$.")):
                yield kp, v, False
            else:
                yield from _path_refs(v, kp)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _path_refs(v, f"{key_path}[{i}]")


def _top_field(jsonpath: str) -> str | None:
    """'$.job-list[0]' -> 'job-list', "$['x'].y" -> 'x'; None for '$', '$$...' and intrinsic functions."""
    m = re.match(r"\$\.([^.\[\s]+)", jsonpath) or re.match(r"\$\['([^']+)'\]", jsonpath)
    return m.group(1) if m else None


def _map_inputs(map_state: dict) -> set | None:
    """Fields visible as `$.x` in the iterator's first state; None when the whole item is passed (no selector)."""
    params = map_state.get("ItemSelector") or map_state.get("Parameters")
    if params is None:
        return None
    return {k[:-2] if k.endswith(".$") else k for k in params}


def _replaces_output(st: dict) -> bool:
    """True when a state can put arbitrary fields at the top of `$` (so ItemsPath may legitimately read them)."""
    if st.get("Type") not in ("Task", "Pass", "Parallel", "Map"):
        return False
    return "ResultPath" not in st or st.get("ResultPath") == "$" or bool(st.get("OutputPath")) or "Result" in st


def lint_asl(asl: dict) -> list[Finding]:
    if not isinstance(asl, dict) or not isinstance(asl.get("States"), dict) or "StartAt" not in asl:
        raise ValueError("not an Amazon States Language definition (needs StartAt and States)")
    out = []
    text = json.dumps(asl)
    for ph in sorted(set(PLACEHOLDER_RE.findall(text))):
        out.append(Finding("HIGH", "asl.placeholder", ph, "placeholder still in the definition; replace it with the real ARN"))
    if asl.get("QueryLanguage") == "JSONata":
        out.append(Finding("INFO", "asl.jsonata", "definition", "JSONata definition: JSONPath checks skipped"))
        return out
    top = list(walk_states(asl["States"], start=asl.get("StartAt")))
    written = {_top_field(st.get("ResultPath") or "") for _, _, st, par, _ in top if par is None}
    any_writer = any(_replaces_output(st) for _, _, st, par, _ in top if par is None and st.get("Type") != "Map")
    for path, name, st, parent, first in top:
        kind = st.get("Type")
        for kp, jp, keyed in _path_refs({k: st.get(k) for k in ("Parameters", "ItemSelector", "Arguments") if st.get(k)}):
            if not keyed:
                out.append(Finding("HIGH", "asl.path_not_resolved", f"{path}: {kp}",
                                   f"value {jp!r} on a key without '.$': Step Functions passes the literal string"))
            elif isinstance(parent, dict) and first and not jp.startswith("$$"):
                visible = _map_inputs(parent)
                field = _top_field(jp)
                if visible is not None and field and field not in visible:
                    out.append(Finding("HIGH", "map.missing_context", f"{path}: {kp}",
                                       f"{jp} is not passed into the Map iteration (only {sorted(visible)}); add "
                                       f'"{field}.$": "$.{field}" to the Map Parameters/ItemSelector'))
        if kind == "Map":
            if not st.get("MaxConcurrency") and "MaxConcurrencyPath" not in st:
                out.append(Finding("WARN", "map.unbounded", path, "MaxConcurrency 0/absent: no limit on parallel iterations "
                                                                  "(downstream quotas and Batch queue depth decide)"))
            items = st.get("ItemsPath") or st.get("Items")
            field = _top_field(items) if isinstance(items, str) else None
            if parent is None and field and field not in written and not any_writer and "ItemReader" not in st:
                out.append(Finding("WARN", "map.items_source", path,
                                   f"ItemsPath {items} is not written by any earlier state; it must come from the "
                                   "execution input"))
            tolerated = any(k in st for k in ("ToleratedFailurePercentage", "ToleratedFailureCount",
                                              "ToleratedFailurePercentagePath", "ToleratedFailureCountPath"))
            if not st.get("Catch") and not tolerated:
                out.append(Finding("INFO", "map.fail_fast", path,
                                   "one failed iteration fails the whole Map; consider ToleratedFailurePercentage or Catch"))
        if kind == "Task":
            res = str(st.get("Resource", ""))
            if not st.get("Retry"):
                out.append(Finding("WARN", "task.no_retry", path, f"no Retry on {res.split(':')[-1] or 'task'}: transient "
                                                                  "errors (throttling, Lambda.ServiceException, Batch API) fail the run"))
            if res.startswith("arn:aws:lambda:"):
                out.append(Finding("INFO", "task.lambda_direct", path, "direct Lambda ARN as Resource; the "
                                   "arn:aws:states:::lambda:invoke integration adds Payload control and standard retries"))
            if res.startswith(BATCH_SUBMIT):
                # JSONata states carry the request in Arguments; a string there is one expression for all of it
                params = st.get("Parameters") if "Parameters" in st else st.get("Arguments")
                params = {} if params is None else params
                if "Parameters.$" not in st and isinstance(params, dict):
                    for req in ("JobName", "JobQueue", "JobDefinition"):
                        if not any(k in params for k in (req, f"{req}.$")):
                            out.append(Finding("HIGH", "batch.missing_field", path, f"submitJob without {req}"))
                if not res.endswith(".sync"):
                    out.append(Finding("INFO", "batch.fire_and_forget", path,
                                       "submitJob without .sync: the workflow does not wait for the job result"))
    return out


# ---------------------------------------------------------------- job definition cross-check
def load_job_definition(doc: dict) -> dict:
    """Accepts a RegisterJobDefinition request or describe-job-definitions output (latest ACTIVE revision)."""
    if isinstance(doc, dict) and "jobDefinitions" in doc:
        active = [j for j in doc["jobDefinitions"] if j.get("status", "ACTIVE") == "ACTIVE"] or doc["jobDefinitions"]
        if not active:
            raise ValueError("describe-job-definitions output has no job definitions")
        doc = max(active, key=lambda j: j.get("revision", 0))
    if not isinstance(doc, dict) or "jobDefinitionName" not in doc:
        raise ValueError("not a job definition (needs jobDefinitionName)")
    return doc


def _container(jd: dict):
    """(command tokens, vCPU or None, kind) for container, multi-node and EKS job definitions."""
    if jd.get("containerProperties"):
        c = jd["containerProperties"]
        v = next((r.get("value") for r in c.get("resourceRequirements") or [] if r.get("type") == "VCPU"), c.get("vcpus"))
        return list(c.get("command") or []), v, "container"
    ranges = (jd.get("nodeProperties") or {}).get("nodeRangeProperties") or []
    if ranges:
        c = ranges[0].get("container") or {}
        v = next((r.get("value") for r in c.get("resourceRequirements") or [] if r.get("type") == "VCPU"), c.get("vcpus"))
        return list(c.get("command") or []), v, "multinode"
    pods = ((jd.get("eksProperties") or {}).get("podProperties") or {}).get("containers") or []
    if pods:
        c = pods[0]
        res = c.get("resources") or {}
        v = (res.get("requests") or {}).get("cpu") or (res.get("limits") or {}).get("cpu")
        return list(c.get("command") or []) + list(c.get("args") or []), v, "eks"
    return [], None, "unknown"


def _definition_name(ref: str) -> str:
    """'arn:aws:batch:r:a:job-definition/name:3' / 'name:3' / 'name' -> 'name'."""
    return ref.split("job-definition/", 1)[-1].split(":", 1)[0]


def check_job_definition(asl: dict, jd: dict) -> list[Finding]:
    out = []
    command, vcpu, kind = _container(jd)
    name = jd["jobDefinitionName"]
    if kind == "unknown":
        return [Finding("INFO", "batch.unsupported_definition", name, "no container, node or EKS properties found")]
    refs = sorted({r for part in command for r in REF_RE.findall(str(part))})
    defaults = set((jd.get("parameters") or {}).keys())
    submits = [(p, st) for p, _, st, _, _ in walk_states(asl.get("States") or {})
               if str(st.get("Resource", "")).startswith(BATCH_SUBMIT)]
    if not submits:  # a cross-check with nothing to check must not read as clean
        out.append(Finding("INFO", "batch.no_submit", name, "no batch:submitJob state in the definition; "
                                                           "Ref:: cross-check skipped"))
    for path, st in submits:
        params = st.get("Parameters") or {}
        if "JobDefinition.$" in params or "Parameters.$" in params or "Parameters.$" in st or st.get("Arguments"):
            out.append(Finding("INFO", "batch.dynamic", path, "job definition or Batch parameters are chosen at run time; "
                                                              "Ref:: cross-check skipped"))
            continue
        jdef = str(params.get("JobDefinition", ""))
        if jdef and not PLACEHOLDER_RE.search(jdef) and _definition_name(jdef) != name:
            out.append(Finding("INFO", "batch.other_definition", path, f"submits {jdef}, not {name}; cross-check skipped"))
            continue
        given = {k[:-2] if k.endswith(".$") else k for k in (params.get("Parameters") or {})}
        for ref in refs:
            if ref not in given and ref not in defaults:
                out.append(Finding("HIGH", "batch.ref_unbound", f"{path}: Ref::{ref}",
                                   f"command {command} uses Ref::{ref} but neither submitJob Parameters nor the job "
                                   "definition's default parameters set it: the container gets the literal text"))
        for extra in sorted(given - set(refs)):
            out.append(Finding("INFO", "batch.param_unused", f"{path}: {extra}",
                               f"Batch parameter {extra} is not referenced by the command"))
    if vcpu is None:
        out.append(Finding("WARN", "batch.no_vcpu", name, f"no vCPU requirement in the {kind} job definition"))
    return out


def job_vcpus(jd: dict | None) -> float:
    if not jd:
        return 1.0
    v = _container(jd)[1]
    try:
        return float(str(v).rstrip("m")) / (1000 if str(v).endswith("m") else 1) if v is not None else 1.0
    except ValueError:
        return 1.0


# ---------------------------------------------------------------- sizing plan
def plan(asl: dict, items: int, chunk: int, job_minutes: float | None, max_vcpus: int | None,
         vcpus_per_job: float = 1.0, key_bytes: int = 40):
    """Jobs, concurrency, waves and wall time for one execution; returns (summary dict, findings)."""
    maps = [(p, st) for p, _, st, _, _ in walk_states(asl["States"]) if st.get("Type") == "Map"]
    if not maps:
        raise ValueError("no Map state to plan")
    path, st = maps[0]
    proc = st.get("ItemProcessor") or st.get("Iterator") or {}
    distributed = (proc.get("ProcessorConfig") or {}).get("Mode") == "DISTRIBUTED" or "ItemReader" in st
    waits = any(".sync" in str(s.get("Resource", "")) or str(s.get("Resource", "")).endswith(".waitForTaskToken")
                for _, _, s, _, _ in walk_states(proc.get("States") or {}))   # .sync, .sync:2, callback tokens
    jobs = math.ceil(items / chunk)
    limits = [DISTRIBUTED_MAP_DEFAULT if distributed else INLINE_MAP_LIMIT]
    if st.get("MaxConcurrency"):
        limits.append(int(st["MaxConcurrency"]))
    if max_vcpus:
        limits.append(max(1, int(max_vcpus // vcpus_per_job)))
    concurrency = max(1, min([jobs] + limits))
    waves = math.ceil(jobs / concurrency)
    summary = {"map": path, "jobs": jobs, "concurrency": concurrency, "waves": waves,
               "items_payload_bytes": jobs * key_bytes}
    out = []
    if not distributed and jobs * key_bytes > PAYLOAD_LIMIT * 0.8:
        out.append(Finding("HIGH" if jobs * key_bytes > PAYLOAD_LIMIT else "WARN", "plan.payload", path,
                           f"~{jobs * key_bytes} bytes of Map items vs the 256 KiB state payload quota; "
                           "use a Distributed Map reading from S3"))
    if "MaxConcurrencyPath" in st:
        out.append(Finding("INFO", "plan.dynamic_concurrency", path, "MaxConcurrencyPath is set at run time; plan "
                                                                     "assumes only the other limits"))
    if not waits:
        out.append(Finding("INFO", "plan.no_wait", path, "iterations do not wait for their jobs (no .sync): the Map "
                                                         "finishes fast and the wall-time estimate does not apply"))
    elif job_minutes:
        wall = waves * job_minutes
        summary["est_minutes"] = round(wall, 1)
        timeout = asl.get("TimeoutSeconds")
        if timeout and wall * 60 > timeout:
            out.append(Finding("HIGH", "plan.timeout", "TimeoutSeconds",
                               f"{jobs} jobs at concurrency {concurrency} need ~{wall:.0f} min > TimeoutSeconds "
                               f"{timeout} ({timeout / 60:.0f} min); raise MaxConcurrency or the timeout"))
    if st.get("MaxConcurrency") and max_vcpus and int(st["MaxConcurrency"]) * vcpus_per_job > max_vcpus:
        out.append(Finding("INFO", "plan.capacity", path, f"MaxConcurrency {st['MaxConcurrency']} x {vcpus_per_job} vCPU "
                           f"exceeds maxvCpus {max_vcpus}; extra jobs wait in RUNNABLE"))
    return summary, out


# ---------------------------------------------------------------- I/O
def read_json(path: str):
    with open(path, "rb") as fh:
        raw = fh.read()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    return json.loads(text)


def fetch_live(arn: str, region: str | None, session=None):
    """Read-only: DescribeStateMachine, then DescribeJobDefinitions for the first submitJob's definition.
    Returns (asl, job_definition or None, notes)."""
    if session is None:
        import boto3
        session = boto3.Session(region_name=region)
    sfn = session.client("stepfunctions", region_name=region)
    asl = json.loads(sfn.describe_state_machine(stateMachineArn=arn)["definition"])
    jd, notes = None, []
    for path, _, st, _, _ in walk_states(asl["States"]):
        ref = (st.get("Parameters") or {}).get("JobDefinition")
        if str(st.get("Resource", "")).startswith(BATCH_SUBMIT) and isinstance(ref, str) and not PLACEHOLDER_RE.search(ref):
            batch = session.client("batch", region_name=region)
            if re.search(r":\d+$", ref.split("job-definition/", 1)[-1]):   # name:rev or ARN with :rev
                found = batch.describe_job_definitions(jobDefinitions=[ref]).get("jobDefinitions") or []
            else:  # jobDefinitions entries need a revision; without one, take the newest ACTIVE by name
                found, kw = [], {"jobDefinitionName": _definition_name(ref), "status": "ACTIVE"}
                while True:
                    page = batch.describe_job_definitions(**kw)
                    found += page.get("jobDefinitions") or []
                    if not page.get("nextToken"):
                        break
                    kw["nextToken"] = page["nextToken"]
            if found:
                jd = load_job_definition({"jobDefinitions": found})
            else:
                notes.append(Finding("INFO", "batch.definition_not_found", path, f"{ref} not found; cross-check skipped"))
            break
    return asl, jd, notes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--asl")
    ap.add_argument("--job-definition")
    ap.add_argument("--state-machine-arn")
    ap.add_argument("--region")
    ap.add_argument("--items", type=int)
    ap.add_argument("--chunk-size", type=int, default=10)
    ap.add_argument("--job-minutes", type=float)
    ap.add_argument("--max-vcpus", type=int)
    ap.add_argument("--fail-on", choices=SEVERITIES, default="HIGH")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="backslashreplace")
    try:
        if bool(args.asl) == bool(args.state_machine_arn):
            raise ValueError("give exactly one of --asl or --state-machine-arn")
        if args.items is not None and (args.items < 1 or args.chunk_size < 1):
            raise ValueError("--items and --chunk-size must be >= 1")
        if any(v is not None and v <= 0 for v in (args.job_minutes, args.max_vcpus)):
            raise ValueError("--job-minutes and --max-vcpus must be > 0")
        if args.state_machine_arn:
            asl, jd, notes = fetch_live(args.state_machine_arn, args.region)
        else:
            asl = read_json(args.asl)
            jd = load_job_definition(read_json(args.job_definition)) if args.job_definition else None
            notes = []
        findings = lint_asl(asl) + notes
        if jd:
            findings += check_job_definition(asl, jd)
        summary = None
        if args.items:
            try:
                summary, extra = plan(asl, args.items, args.chunk_size, args.job_minutes, args.max_vcpus, job_vcpus(jd))
                findings += extra
            except ValueError as exc:             # e.g. no Map state: keep the lint findings
                findings.append(Finding("INFO", "plan.skipped", "plan", str(exc)))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    findings.sort(key=lambda f: (-SEVERITIES.index(f.severity), f.check, f.where))
    if args.json:
        print(json.dumps({"findings": [asdict(f) for f in findings], "plan": summary}, indent=2))
    else:
        for f in findings:
            print(f"{f.severity:<5} {f.check:<22} {f.where}: {f.message}")
        if summary:
            print("plan: " + ", ".join(f"{k}={v}" for k, v in summary.items()))
        print("summary: " + ", ".join(f"{sum(f.severity == s for f in findings)} {s}" for s in reversed(SEVERITIES)))
    threshold = SEVERITIES.index(args.fail_on)
    return 1 if any(SEVERITIES.index(f.severity) >= threshold for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
