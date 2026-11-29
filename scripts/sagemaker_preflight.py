"""Offline checks for SageMaker settings that stop an endpoint or a training job from starting. Each of them
otherwise shows up only after a deploy or a job has failed.

- `check_container`: one model container (from a CreateModel request or DescribeModel output):
  - environment values that are empty (a console form can save a field before its value commits);
  - worker counts (MODEL_SERVER_WORKERS, SAGEMAKER_MODEL_SERVER_WORKERS, SAGEMAKER_GUNICORN_WORKERS) that
    aren't positive integers;
  - Hugging Face TGI containers: HF_MODEL_ID set (the SageMaker entrypoint exits without it), SM_NUM_GPUS
    a positive integer and at most the instance's GPUs (`gpus`), and MAX_TOTAL_TOKENS greater than each of
    MAX_INPUT_TOKENS and its legacy name MAX_INPUT_LENGTH that is set (the total is prompt plus generated
    tokens), and not both names set (the launcher rejects that); counts must be plain digits;
  - with `expect_tag`, the image tag.
- `check_models`: the same for every container in a CreateModel request, DescribeModel output or a bare
  container dict.
- `check_ecr_pull_policy`: an ECR repository policy (or get-repository-policy output) must Allow
  sagemaker.amazonaws.com ecr:BatchGetImage, ecr:GetDownloadUrlForLayer and ecr:BatchCheckLayerAvailability,
  with no condition this check can't judge and no Deny that could match.
- `check_hyperparameters`: hyperparameters (a CreateTrainingJob request, DescribeTrainingJob output or a
  bare dict) against ranges your training script accepts, written like "epochs=[1,100]" or
  "learning_rate=(0,0.1]".
- CLI: `model`, `ecr-policy`, `hyperparameters`. Each reads JSON from a file, or from stdin with `-`.

Python 3.10+, standard library only; it never calls AWS. Test: python -m pytest -q test_sagemaker_preflight.py

    aws sagemaker describe-model --model-name m > model.json
    python sagemaker_preflight.py model model.json --gpus 1 --expect-tag v1.0-stable
    aws ecr get-repository-policy --repository-name r | python sagemaker_preflight.py ecr-policy -
    python sagemaker_preflight.py hyperparameters job.json --range "epochs=[1,100]" --range "learning_rate=(0,0.1]"

Exit codes: 0 no findings, 1 findings, 2 bad arguments or unreadable input.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import sys

WORKER_VARS = ("MODEL_SERVER_WORKERS", "SAGEMAKER_MODEL_SERVER_WORKERS", "SAGEMAKER_GUNICORN_WORKERS")
PULL_ACTIONS = ("ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability")
SAGEMAKER = "sagemaker.amazonaws.com"
_RANGE = re.compile(r"^\s*([^=\s]+)\s*=\s*([\[(])\s*([^,\s]+)\s*,\s*([^\])\s]+)\s*([\])])\s*$")


def _int(value) -> int | None:
    """Plain digits only: " 1" and "1_024" are not counts a launcher's argument parser accepts."""
    text = str(value)
    return int(text) if re.fullmatch(r"[0-9]+", text) else None


def image_tag(image: str) -> str | None:
    """"acct.dkr.ecr.region.amazonaws.com/repo:tag" -> "tag"; a digest -> "sha256:..."; no tag -> None."""
    last = image.rsplit("/", 1)[-1]
    if "@" in last:
        return last.split("@", 1)[1]
    return last.split(":", 1)[1] if ":" in last else None


def _is_tgi(image: str, env: dict) -> bool:
    return "HF_MODEL_ID" in env or "tgi" in image.lower()


def _check_tgi(env: dict, gpus: int | None) -> list[str]:
    out = []
    if "HF_MODEL_ID" not in env:  # an empty value is reported with the other empty values
        out.append("HF_MODEL_ID is not set: the TGI SageMaker entrypoint exits without it")
    if "SM_NUM_GPUS" in env:  # absent: TGI shards across every GPU it finds
        n = _int(env["SM_NUM_GPUS"])
        if n is None or n < 1:
            out.append(f"SM_NUM_GPUS={env['SM_NUM_GPUS']!r}: must be a positive integer (TGI's shard count)")
        elif gpus is not None and n > gpus:
            out.append(f"SM_NUM_GPUS={n} but the instance has {gpus} GPU(s)")
    if "MAX_INPUT_TOKENS" in env and "MAX_INPUT_LENGTH" in env:  # the launcher's argument validation rejects this
        out.append("MAX_INPUT_TOKENS and MAX_INPUT_LENGTH are both set: the TGI launcher refuses to start; "
                   "keep only MAX_INPUT_TOKENS")
    if "MAX_TOTAL_TOKENS" not in env:
        return out
    total = _int(env["MAX_TOTAL_TOKENS"])
    for in_key in ("MAX_INPUT_TOKENS", "MAX_INPUT_LENGTH"):  # older images may read either, so check each one set
        if in_key not in env:
            continue
        inp = _int(env[in_key])
        if total is None or inp is None:
            out.append(f"MAX_TOTAL_TOKENS and {in_key} must be integers")
        elif total <= inp:
            out.append(f"MAX_TOTAL_TOKENS={total} must be greater than {in_key}={inp} "
                       f"(the total is the prompt plus the generated tokens)")
    return out


def check_container(container: dict, gpus: int | None = None, expect_tag: str | None = None) -> list[str]:
    """One container definition ({"Image", "Environment", ...}) -> findings (empty = none)."""
    if not isinstance(container, dict):
        raise ValueError("a container must be a JSON object")
    image = str(container.get("Image") or "")
    env = container.get("Environment")
    env = {} if env is None else env
    if not isinstance(env, dict):
        raise ValueError("Environment must be a JSON object")
    out = [f"{k} is empty" for k, v in env.items() if v is None or not str(v).strip()]
    for k in WORKER_VARS:
        if k in env and str(env[k]).strip() and ((_int(env[k]) or 0) < 1):
            out.append(f"{k}={env[k]!r}: must be a positive integer, or no worker serves requests")
    if _is_tgi(image, env):
        out += _check_tgi(env, gpus)
    if expect_tag is not None:
        if not image:
            out.append("no Image to check the tag of")
        elif image_tag(image) != expect_tag:
            out.append(f"image tag is {image_tag(image) or '(none)'}, expected {expect_tag}")
    return out


def check_models(doc: dict, gpus: int | None = None, expect_tag: str | None = None) -> list[str]:
    """CreateModel request, DescribeModel output or a bare container -> findings, prefixed per container."""
    if not isinstance(doc, dict):
        raise ValueError("expected a JSON object")
    containers = ([doc["PrimaryContainer"]] if doc.get("PrimaryContainer") else []) + list(doc.get("Containers") or [])
    if not containers and "Image" in doc:
        containers = [doc]
    if not containers:
        raise ValueError("no PrimaryContainer, Containers or Image found")
    out = []
    for i, c in enumerate(containers):
        label = (c.get("ContainerHostname") if isinstance(c, dict) else None) or f"container {i}"
        out += [f"{label}: {p}" for p in check_container(c, gpus, expect_tag)]
    return out


def unwrap_policy(doc) -> dict:
    """A policy document, or get-repository-policy output (the policy as a string in "policyText")."""
    if isinstance(doc, dict) and isinstance(doc.get("policyText"), str):
        doc = json.loads(doc["policyText"])
    if not isinstance(doc, dict) or "Statement" not in doc:
        raise ValueError("no Statement found: pass a policy document or get-repository-policy output")
    st = doc["Statement"]
    return {**doc, "Statement": [st] if isinstance(st, dict) else list(st)}


def _listify(v) -> list:
    return [v] if isinstance(v, str) else list(v or [])


def _names_sagemaker(principal) -> bool:
    return isinstance(principal, dict) and SAGEMAKER in _listify(principal.get("Service"))


def _could_match_sagemaker(st: dict) -> bool:
    p = st.get("Principal")
    return p == "*" or _names_sagemaker(p) or (isinstance(p, dict) and "*" in _listify(p.get("AWS"))) \
        or "NotPrincipal" in st


def _covers(st: dict, action: str) -> bool:
    if "NotAction" in st:  # Deny-everything-except: matches unless the action is listed
        return not any(fnmatch.fnmatch(action.lower(), a.lower()) for a in _listify(st["NotAction"]))
    return any(fnmatch.fnmatch(action.lower(), a.lower()) for a in _listify(st.get("Action")))


def check_ecr_pull_policy(policy) -> list[str]:
    """Repository policy -> findings about SageMaker pulling images from the repository."""
    stmts = unwrap_policy(policy)["Statement"]
    out = []
    for i, st in enumerate(stmts):
        if st.get("Effect") == "Deny" and _could_match_sagemaker(st):
            hit = [a for a in PULL_ACTIONS if _covers(st, a)]
            if hit:
                out.append(f"{st.get('Sid', f'statement {i}')}: a Deny that can match SageMaker covers {hit}"
                           + ("; check that its Condition lets the SageMaker pull through" if st.get("Condition")
                              else ""))
    allows = [st for st in stmts if st.get("Effect") == "Allow" and _names_sagemaker(st.get("Principal"))]
    for a in PULL_ACTIONS:
        plain = [st for st in allows if _covers(st, a) and not st.get("Condition")]
        if plain:
            continue
        cond = [st for st in allows if _covers(st, a)]
        out.append(f"{a}: only allowed for {SAGEMAKER} under a Condition this check can't judge" if cond
                   else f"{a}: no Allow for {SAGEMAKER} (a Principal * statement doesn't count here)")
    return out


def parse_range(text: str) -> tuple[str, float, float, bool, bool]:
    """"learning_rate=(0,0.1]" -> ("learning_rate", 0.0, 0.1, False, True): name, low, high, closed ends."""
    m = _RANGE.match(text)
    if not m:
        raise ValueError(f"bad range {text!r}: write NAME=[LOW,HIGH], with ( or ) for an open end")
    name, lb, lo, hi, rb = m.groups()
    low, high = float(lo), float(hi)
    if math.isnan(low) or math.isnan(high) or low > high:
        raise ValueError(f"bad range {text!r}: LOW must not exceed HIGH")
    return name, low, high, lb == "[", rb == "]"


def check_hyperparameters(doc: dict, ranges: list[str]) -> list[str]:
    """Hyperparameters -> findings for values that are missing, not numbers or outside their range."""
    if not isinstance(doc, dict):
        raise ValueError("expected a JSON object")
    hp = doc.get("HyperParameters", doc)
    if not isinstance(hp, dict):
        raise ValueError("HyperParameters must be a JSON object")
    out = []
    for text in ranges:
        name, low, high, low_closed, high_closed = parse_range(text)
        if name not in hp:
            out.append(f"{name}: not set")
            continue
        raw = str(hp[name]).strip().strip('"')  # SageMaker Python SDK v2 JSON-encodes values
        try:
            v = float(raw)
        except ValueError:
            out.append(f"{name}={hp[name]!r}: not a number")
            continue
        above = v > low if not low_closed else v >= low
        below = v < high if not high_closed else v <= high
        if not (math.isfinite(v) and above and below):
            span = "".join(text.split("=", 1)[1].split())  # the bounds as written; :g would round them
            out.append(f"{name}={raw} is outside {span}")
    return out


def _load(path: str):
    if path == "-":
        return json.loads(sys.stdin.read().lstrip("\ufeff"))
    with open(path, encoding="utf-8-sig") as f:  # -sig: PowerShell redirection can add a BOM
        return json.load(f)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Offline checks for SageMaker model, ECR and training settings.")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("model", help="container environment, TGI settings and image tag")
    m.add_argument("file", help="CreateModel request or describe-model output; - for stdin")
    m.add_argument("--gpus", type=int, help="GPUs on the instance type, to bound SM_NUM_GPUS")
    m.add_argument("--expect-tag", help="the image tag that should be deployed")
    e = sub.add_parser("ecr-policy", help="can SageMaker pull from this repository?")
    e.add_argument("file", help="repository policy or get-repository-policy output; - for stdin")
    h = sub.add_parser("hyperparameters", help="hyperparameters against declared ranges")
    h.add_argument("file", help="CreateTrainingJob request, describe-training-job output or a dict; - for stdin")
    h.add_argument("--range", action="append", required=True, dest="ranges",
                   help='NAME=[LOW,HIGH]; ( or ) for an open end, e.g. "learning_rate=(0,0.1]"; repeat')
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        doc = _load(args.file)
        if args.cmd == "model":
            findings = check_models(doc, args.gpus, args.expect_tag)
        elif args.cmd == "ecr-policy":
            findings = check_ecr_pull_policy(doc)
        else:
            findings = check_hyperparameters(doc, args.ranges)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:  # deep JSON: RecursionError
        print(f"{args.cmd} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(findings) if findings else f"{args.cmd}: no findings")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
