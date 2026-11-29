"""Lint Kubernetes manifests for services behind the AWS Load Balancer Controller, then probe the ALB paths.
For several services on EKS behind one internet-facing ALB with path routing.

The checks look across the whole set of files, because the bugs that bite at deploy time are usually
between files: a Service whose selector matches no pod template, an Ingress backend with no Service, or the
same Ingress object defined in two files, where the second `kubectl apply` replaces the first one's rules.

- `load`: (file, object) for every YAML document; `kind: List` is expanded. Needs PyYAML.
- `lint`: typed findings, (ERROR | WARN, message):
  - ERROR: a placeholder left in a file (`[Enter ...]`, `your-account-id`, `REPLACE_ME`, `<UPPER_CASE>`);
    an image that is a YAML list (an unreplaced `[...]`), empty, `:latest` or untagged; a Service selector
    that matches no pod template; a numeric `targetPort` that is not a `containerPort`; an Ingress backend
    Service missing from the set; an Ingress defined in several files whose last file drops paths.
  - WARN: no resource requests or readinessProbe on a Deployment, StatefulSet or DaemonSet container;
    a Deployment with fewer than 2 replicas and no HorizontalPodAutoscaler; an internet-facing Ingress with
    no `certificate-arn`; an Ingress defined in several files that repeats every path (use an IngressGroup).
- `probe`: GET each path on the ALB host; no redirects followed, URL credentials refused, transport and
  protocol errors reported per path.
- CLI: `lint FILE...` and `probe HOST --paths ...`.

    python k8s_manifest_lint.py lint k8s/*.yaml
    python k8s_manifest_lint.py probe k8s-myapp-0123456789.us-east-1.elb.amazonaws.com --paths /orders /payments

Exit codes: lint 0 clean or warnings only, 1 errors, 2 unreadable input, invalid YAML, no Kubernetes objects or
no PyYAML. probe 0 every path returned 200, 1 any other result, 2 a bad URL. Python 3.10+; PyYAML for lint,
standard library only for probe. Test: python -m pytest -q test_k8s_manifest_lint.py
"""

from __future__ import annotations

import argparse
import http.client
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Any, Callable, Iterable

ERROR, WARN = "error", "warn"
Finding = tuple[str, str]  # (ERROR | WARN, message)

# Bracketed prompts and known tokens in any case; <ANGLE_PLACEHOLDERS> only in upper case with an underscore,
# so HTML-ish text such as <html> or <b> in comments is not flagged.
PLACEHOLDER = re.compile(r"(?i:\[Enter [^\]]*\]|your-account-id|REPLACE_?ME)|<[A-Z][A-Z0-9]*_[A-Z0-9_]*>")
SERVING = ("Deployment", "StatefulSet", "DaemonSet")
WORKLOADS = SERVING + ("ReplicaSet", "Job", "CronJob", "Pod")


def _d(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x: Any) -> list:
    return x if isinstance(x, list) else []


def load(paths: Iterable[str]) -> list[tuple[str, dict]]:
    """(file, object) for every non-empty YAML document; `kind: List` is expanded. ValueError on invalid YAML
    or a document that is not a Kubernetes object."""
    import yaml  # lint only; probe works without PyYAML

    out = []
    for p in paths:
        with open(p, encoding="utf-8-sig") as f:
            try:
                docs = list(yaml.safe_load_all(f))
            except (yaml.YAMLError, RecursionError) as exc:  # RecursionError: nesting too deep to parse
                raise ValueError(f"{p}: invalid YAML: {type(exc).__name__}") from exc
        for doc in docs:
            if doc is None:
                continue
            items = _l(doc.get("items")) if isinstance(doc, dict) and doc.get("kind") == "List" else [doc]
            for obj in items:
                if not isinstance(obj, dict) or "kind" not in obj:
                    raise ValueError(f"{p}: a document is not a Kubernetes object")
                out.append((p, obj))
    return out


def _ns(obj: dict) -> str:
    return str(_d(obj.get("metadata")).get("namespace", "default"))


def _name(obj: dict) -> str:
    return str(_d(obj.get("metadata")).get("name", "?"))


def _pod(obj: dict) -> tuple[dict, dict]:
    """(pod labels, pod spec) of a workload or Pod."""
    if obj.get("kind") == "Pod":
        return _d(_d(obj.get("metadata")).get("labels")), _d(obj.get("spec"))
    spec = _d(obj.get("spec"))
    if obj.get("kind") == "CronJob":
        spec = _d(_d(spec.get("jobTemplate")).get("spec"))
    tpl = _d(spec.get("template"))
    return _d(_d(tpl.get("metadata")).get("labels")), _d(tpl.get("spec"))


def _containers(pod_spec: dict) -> list[dict]:
    return [c for c in _l(pod_spec.get("containers")) + _l(pod_spec.get("initContainers")) if isinstance(c, dict)]


def _check_image(cw: str, image: Any, raw_scanned: bool = False) -> list[Finding]:
    if not isinstance(image, str):  # `image: [Enter ...]` parses as a YAML list, and kubectl rejects the object
        return [(ERROR, f"{cw}: image is a {type(image).__name__}, not a string (unreplaced [..] placeholder?)")]
    if not image:
        return [(ERROR, f"{cw}: no image")]
    if PLACEHOLDER.search(image):  # reported once: from the raw text when the file was scanned, else here
        return [] if raw_scanned else [(ERROR, f"{cw}: image {image} still holds a placeholder")]
    ref = image.rsplit("/", 1)[-1]
    if "@sha256:" not in image and (":" not in ref or ref.endswith(":latest")):
        return [(ERROR, f"{cw}: image {image} is :latest or untagged (not reproducible; pin a tag or digest)")]
    return []


def _workload_findings(loads: list[tuple[str, dict]], hpa_targets: set,
                       scanned: frozenset = frozenset()) -> tuple[list[Finding], dict, dict]:
    """Findings per workload, plus pod labels and declared container ports keyed (ns, kind, name)."""
    out: list[Finding] = []
    pod_labels: dict[tuple[str, str, str], dict] = {}  # a Pod and a Deployment may share a name
    ports_by: dict[tuple[str, str, str], set] = {}
    for p, w in loads:
        key, where = (_ns(w), str(w["kind"]), _name(w)), f"{p}: {w['kind']} {_ns(w)}/{_name(w)}"
        labels, pod_spec = _pod(w)
        pod_labels[key] = labels
        ports_by[key] = {pt.get("containerPort") for c in _containers(pod_spec) for pt in _l(c.get("ports"))
                         if isinstance(pt, dict) and isinstance(pt.get("containerPort"), (int, str))}
        reps = _d(w.get("spec")).get("replicas", 1)
        if w["kind"] == "Deployment" and isinstance(reps, int) and reps < 2 and (key[0], key[2]) not in hpa_targets:
            out.append((WARN, f"{where}: replicas {reps} (one pod = an outage on every node drain or rollout)"))
        for c in _containers(pod_spec):
            cw = f"{where} container {c.get('name')}"
            out += _check_image(cw, c.get("image"), p in scanned)
            if w["kind"] in SERVING:
                if not _d(_d(c.get("resources")).get("requests")):
                    out.append((WARN, f"{cw}: no resource requests (the scheduler places it blind; with limits "
                                      f"only, requests default to the limits)"))
                if not c.get("readinessProbe"):
                    out.append((WARN, f"{cw}: no readinessProbe (traffic reaches pods before the app is up)"))
    return out, pod_labels, ports_by


def _service_findings(svcs: dict, pod_labels: dict, ports_by: dict, have_workloads: bool) -> list[Finding]:
    out: list[Finding] = []
    for (ns, name), (p, s) in svcs.items():
        spec = _d(s.get("spec"))
        sel = _d(spec.get("selector"))
        matches = [k for k, labels in pod_labels.items()
                   if k[0] == ns and sel and all(labels.get(a) == b for a, b in sel.items())]
        if have_workloads and sel and not matches:
            out.append((ERROR, f"{p}: Service {ns}/{name} selector {sel} matches no pod template in these files"))
        declared = set().union(*(ports_by[k] for k in matches)) if matches else set()
        for port in _l(spec.get("ports")):
            tp = _d(port).get("targetPort", _d(port).get("port"))
            if isinstance(tp, int) and declared and tp not in declared:  # containerPort is optional; skip if none
                out.append((ERROR, f"{p}: Service {ns}/{name} targetPort {tp} is not a containerPort of "
                                   f"{matches[0][2]}"))
    return out


def _ingress_findings(ings: list[tuple[str, dict]], svcs: dict) -> list[Finding]:
    out: list[Finding] = []

    def backend_ok(where: str, ns: str, backend: dict) -> None:
        if "resource" in backend:
            return
        svc_name = _d(backend.get("service")).get("name")
        if not svc_name:
            out.append((ERROR, f"{where} has no service backend"))
        elif svcs and (ns, str(svc_name)) not in svcs:
            out.append((ERROR, f"{where} -> Service {svc_name} not defined in these files"))

    seen: dict[tuple[str, str], list[tuple[str, set]]] = defaultdict(list)
    for p, ing in ings:
        ns, iw = _ns(ing), f"{p}: Ingress {_ns(ing)}/{_name(ing)}"
        spec, paths = _d(ing.get("spec")), set()
        if "defaultBackend" in spec:
            backend_ok(f"{iw} defaultBackend", ns, _d(spec.get("defaultBackend")))
        for rule in _l(spec.get("rules")):
            for hp in _l(_d(_d(rule).get("http")).get("paths")):
                hp = _d(hp)
                path = str(hp.get("path", "<none>"))
                paths.add(path)
                backend_ok(f"{iw} path {path}", ns, _d(hp.get("backend")))
        ann = _d(_d(ing.get("metadata")).get("annotations"))
        if ann.get("alb.ingress.kubernetes.io/scheme") == "internet-facing" and \
                "alb.ingress.kubernetes.io/certificate-arn" not in ann:
            out.append((WARN, f"{iw} is internet-facing with no certificate-arn (plain HTTP)"))
        seen[(ns, _name(ing))].append((p, paths))
    for (ns, name), defs in seen.items():
        files = {d[0] for d in defs}
        if len(defs) > 1 and len(files) > 1:  # the same object in several files: the last apply wins
            last_file, last_paths = defs[-1]
            lost = set().union(*(d[1] for d in defs[:-1])) - last_paths
            if lost:
                out.append((ERROR, f"Ingress {ns}/{name} is defined in {len(files)} files; applying {last_file} "
                                   f"last drops paths {sorted(lost)}"))
            else:
                out.append((WARN, f"Ingress {ns}/{name} is defined in {len(files)} files "
                                  f"({', '.join(sorted(files))}); each apply replaces the previous one, so every "
                                  f"file must repeat every path. Use alb.ingress.kubernetes.io/group.name with "
                                  f"one Ingress per app"))
    return out


def lint(objs: list[tuple[str, dict]], raw: dict[str, str] | None = None) -> list[Finding]:
    """Findings for a set of (file, object); raw maps file -> text, for the placeholder scan."""
    out: list[Finding] = []
    for path, text in (raw or {}).items():
        for m in sorted(set(PLACEHOLDER.findall(text))):
            out.append((ERROR, f"{path}: placeholder {m!r} still in the file"))
    loads = [(p, o) for p, o in objs if o.get("kind") in WORKLOADS]
    svcs = {(_ns(o), _name(o)): (p, o) for p, o in objs if o.get("kind") == "Service"}
    hpa_targets = {(_ns(o), str(_d(_d(o.get("spec")).get("scaleTargetRef")).get("name")))
                   for _, o in objs if o.get("kind") == "HorizontalPodAutoscaler"}
    found, pod_labels, ports_by = _workload_findings(loads, hpa_targets, frozenset(raw or {}))
    out += found
    out += _service_findings(svcs, pod_labels, ports_by, bool(loads))
    out += _ingress_findings([(p, o) for p, o in objs if o.get("kind") == "Ingress"], svcs)
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # a redirect is not a 200
        return None


_OPEN = urllib.request.build_opener(_NoRedirect).open


def probe(base: str, paths: list[str], opener: Callable = _OPEN, timeout: float = 15) -> dict[str, Any]:
    """{path: status code or error text}. base may omit the scheme (http:// is assumed). Any path, query or
    fragment in base is ignored."""
    if "://" not in base:
        base = "http://" + base
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("expected an http(s) host, e.g. k8s-myapp-0123456789.us-east-1.elb.amazonaws.com")
    if parts.username is not None or parts.password is not None:
        raise ValueError("credentials in the URL are not supported")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("invalid port in the URL") from None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    root = f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")
    out: dict[str, Any] = {}
    for p in paths:
        url = root + "/" + p.lstrip("/")
        try:
            with opener(url, timeout=timeout) as resp:
                out[p] = resp.status
        except urllib.error.HTTPError as e:
            out[p] = e.code
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:  # ValueError: non-ASCII
            out[p] = f"error: {type(e).__name__}"
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lint Kubernetes manifests for the AWS Load Balancer Controller; "
                                             "probe ALB paths.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    li = sub.add_parser("lint", help="check a set of manifest files together")
    li.add_argument("files", nargs="+")
    pr = sub.add_parser("probe", help="GET each path on the ALB; 0 only if all are 200")
    pr.add_argument("url", help="ALB DNS name or http(s) URL")
    pr.add_argument("--paths", nargs="+", required=True, help="e.g. /orders /payments")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "lint":
            raw = {}
            for p in args.files:
                with open(p, encoding="utf-8-sig") as f:
                    raw[p] = f.read()
            objs = load(args.files)
            if not objs:  # nothing to check is not the same as clean
                raise ValueError("no Kubernetes objects in these files")
            findings = lint(objs, raw)
            print("\n".join(msg + (" [warn]" if sev == WARN else "") for sev, msg in findings) or "OK")
            return 1 if any(sev == ERROR for sev, _ in findings) else 0
        res = probe(args.url, args.paths)
        for p, code in res.items():
            print(f"{p}: {code}")
        return 0 if all(c == 200 for c in res.values()) else 1
    except (OSError, ValueError, ImportError, RecursionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
