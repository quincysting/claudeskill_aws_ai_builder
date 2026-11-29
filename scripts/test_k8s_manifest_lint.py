"""Tests for k8s_manifest_lint.py. No cluster or network needed.

Run: python -m pytest -q test_k8s_manifest_lint.py
"""

import http.client
import io
import os
import tempfile
import urllib.error
from contextlib import contextmanager, redirect_stderr, redirect_stdout

import pytest

yaml = pytest.importorskip("yaml")

import k8s_manifest_lint as kl  # noqa: E402

IMG = "111122223333.dkr.ecr.us-east-1.amazonaws.com/orders:v1.4.2"


def dep(name, image=IMG, replicas=2, port=80, probe=True, requests=True):
    c = {"name": f"{name}-container", "image": image, "resources": {"limits": {"memory": "100Mi", "cpu": "200m"}}}
    if port is not None:
        c["ports"] = [{"containerPort": port}]
    if requests:
        c["resources"]["requests"] = {"memory": "64Mi", "cpu": "100m"}
    if probe:
        c["readinessProbe"] = {"httpGet": {"path": f"/{name}", "port": 80}}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": f"{name}-app", "namespace": "shop"},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": f"{name}-app"}},
                     "template": {"metadata": {"labels": {"app": f"{name}-app"}}, "spec": {"containers": [c]}}}}


def svc(name, target=80, sel=None, svc_name=None):
    return {"apiVersion": "v1", "kind": "Service",
            "metadata": {"name": svc_name or f"{name}-service", "namespace": "shop"},
            "spec": {"type": "ClusterIP", "selector": sel or {"app": f"{name}-app"},
                     "ports": [{"port": 80, "targetPort": target}]}}


def ing(paths, name="shop-ingress", tls=True):
    ann = {"alb.ingress.kubernetes.io/scheme": "internet-facing", "alb.ingress.kubernetes.io/target-type": "ip"}
    if tls:
        ann["alb.ingress.kubernetes.io/certificate-arn"] = "arn:aws:acm:us-east-1:111122223333:certificate/x"
    return {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
            "metadata": {"name": name, "namespace": "shop", "annotations": ann},
            "spec": {"ingressClassName": "alb", "rules": [{"http": {"paths": [
                {"path": p, "pathType": "Prefix", "backend": {"service": {"name": s, "port": {"number": 80}}}}
                for p, s in paths]}}]}}


def errors(out):
    return [m for s, m in out if s == kl.ERROR]


def test_clean_set_has_no_findings() -> None:
    objs = [("a.yaml", dep("orders")), ("a.yaml", svc("orders")), ("p.yaml", dep("payments")),
            ("p.yaml", svc("payments")),
            ("i.yaml", ing([("/orders", "orders-service"), ("/payments", "payments-service")]))]
    assert kl.lint(objs) == []


def test_typical_problems() -> None:
    list_image = yaml.safe_load("image: [Enter your image URI]")["image"]  # a list, not a str
    objs = [("o.yaml", dep("orders", image=list_image, probe=False, requests=False)),
            ("o.yaml", svc("orders")),
            ("p.yaml", dep("payments", image="repo/payments:latest", replicas=1)),
            ("p.yaml", svc("payments", target=8081)),  # the Dockerfile EXPOSEs 8081, the app listens on 80
            ("x.yaml", svc("ghost", sel={"app": "nope"})),
            ("o-ing.yaml", ing([("/orders", "orders-service")], tls=False)),
            ("p-ing.yaml", ing([("/payments", "payments-service"), ("/orders", "orders-service"),
                                ("/refunds", "refunds-service")]))]
    out = kl.lint(objs, raw={"o.yaml": "image: [Enter your image URI]"})
    expect = [
        (kl.ERROR, "o.yaml: placeholder '[Enter your image URI]' still in the file"),
        (kl.ERROR, "image is a list, not a string"),
        (kl.WARN, "no resource requests"),
        (kl.WARN, "no readinessProbe"),
        (kl.WARN, "replicas 1"),
        (kl.ERROR, "image repo/payments:latest is :latest or untagged"),
        (kl.ERROR, "x.yaml: Service shop/ghost-service selector {'app': 'nope'} matches no pod template"),
        (kl.ERROR, "p.yaml: Service shop/payments-service targetPort 8081 is not a containerPort of payments-app"),
        (kl.ERROR, "path /refunds -> Service refunds-service not defined in these files"),
        (kl.WARN, "o-ing.yaml: Ingress shop/shop-ingress is internet-facing with no certificate-arn"),
        (kl.WARN, "Ingress shop/shop-ingress is defined in 2 files"),
    ]
    for sev, text in expect:
        assert any(s == sev and text in m for s, m in out), (sev, text, out)
    assert len(out) == len(expect), out


def test_duplicate_ingress_that_drops_paths_is_an_error() -> None:
    objs = [("a.yaml", dep("orders")), ("a.yaml", svc("orders")), ("p.yaml", dep("payments")),
            ("p.yaml", svc("payments")),
            ("o-ing.yaml", ing([("/orders", "orders-service")])),
            ("p-ing.yaml", ing([("/payments", "payments-service")]))]  # forgot to repeat /orders
    assert kl.lint(objs) == [(kl.ERROR, "Ingress shop/shop-ingress is defined in 2 files; applying "
                                        "p-ing.yaml last drops paths ['/orders']")]


def test_ingress_group_with_one_ingress_per_app_is_clean() -> None:
    a, b = ing([("/orders", "orders-service")], name="orders"), ing([("/payments", "payments-service")], name="payments")
    for i, order in ((a, "10"), (b, "20")):
        i["metadata"]["annotations"].update({"alb.ingress.kubernetes.io/group.name": "shop",
                                             "alb.ingress.kubernetes.io/group.order": order})
    objs = [("a.yaml", dep("orders")), ("a.yaml", svc("orders")), ("a.yaml", a),
            ("p.yaml", dep("payments")), ("p.yaml", svc("payments")), ("p.yaml", b)]
    assert kl.lint(objs) == []


def test_odd_shapes_and_edge_cases() -> None:
    # malformed-but-parseable shapes must not crash
    weird = [{"kind": "Deployment", "metadata": "x"}, {"kind": "Deployment", "spec": "x"},
             {"kind": "Deployment", "spec": {"template": [1]}},
             {"kind": "Deployment", "spec": {"template": {"spec": {"containers": {"a": 1}}}}},
             {"kind": "Deployment", "spec": {"template": {"spec": {"containers": ["x", {"ports": ["80", {
                 "containerPort": [1]}]}]}}}},
             {"kind": "Service", "spec": {"selector": ["a"], "ports": ["80"]}},
             {"kind": "Ingress", "metadata": {"annotations": ["x"], "labels": [1]}, "spec": {"rules": "x"}},
             {"kind": "Deployment", "metadata": {"name": ["unhashable"]}}]
    kl.lint([("w.yaml", o) for o in weird])
    # a path-less Ingress entry next to a duplicate must not crash the sort
    a = ing([("/a", "s")])
    a["spec"]["rules"][0]["http"]["paths"].append({"pathType": "ImplementationSpecific",
                                                   "backend": {"service": {"name": "s"}}})
    b = {"kind": "Ingress", "metadata": {"name": "shop-ingress", "namespace": "shop"}}
    assert "drops paths ['/a', '<none>']" in errors(kl.lint([("a.yaml", a), ("b.yaml", b)]))[0]
    # no declared containerPort -> no targetPort finding
    assert kl.lint([("c.yaml", dep("orders", port=None)), ("c.yaml", svc("orders", target=8080))]) == []
    # a resource name cannot downgrade an error to a warning
    out = kl.lint([("c.yaml", dep("orders")), ("c.yaml", svc("orders", target=8080, svc_name="x [warn]"))])
    assert len(errors(out)) == 1 and "targetPort 8080" in errors(out)[0]
    # <html> and <b> are not placeholders, <AWS_ACCOUNT_ID> is
    out = kl.lint([], raw={"f.yaml": "image: <AWS_ACCOUNT_ID>.dkr # <html> <b>bold</b> <Id>"})
    assert [m for _, m in out] == ["f.yaml: placeholder '<AWS_ACCOUNT_ID>' still in the file"], out
    # Job-backed Service, HPA-managed single replica, resource and missing backends
    job = {"kind": "CronJob", "metadata": {"name": "batch", "namespace": "shop"},
           "spec": {"jobTemplate": {"spec": {"template": {"metadata": {"labels": {"app": "batch"}},
                                                          "spec": {"containers": [{"name": "c", "image": IMG}]}}}}}}
    hpa = {"kind": "HorizontalPodAutoscaler", "metadata": {"name": "h", "namespace": "shop"},
           "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "orders-app"}}}
    odd = ing([("/x", "orders-service")])
    odd["spec"]["rules"][0]["http"]["paths"] += [{"path": "/r", "backend": {"resource": {"kind": "Bucket"}}},
                                                 {"path": "/n", "backend": {}}]
    odd["spec"]["defaultBackend"] = {"service": {"name": "nope"}}
    out = kl.lint([("j.yaml", job), ("j.yaml", svc("batch", sel={"app": "batch"})),
                   ("d.yaml", dep("orders", replicas=1)), ("d.yaml", svc("orders")), ("h.yaml", hpa),
                   ("i.yaml", odd)])
    assert sorted(errors(out)) == ["i.yaml: Ingress shop/shop-ingress defaultBackend -> Service nope not "
                                   "defined in these files",
                                   "i.yaml: Ingress shop/shop-ingress path /n has no service backend"], out
    # a Pod named like a Deployment must not hide the Deployment's labels
    pod = {"kind": "Pod", "metadata": {"name": "orders-app", "namespace": "shop", "labels": {"app": "zz"}},
           "spec": {"containers": [{"name": "c", "image": IMG}]}}
    assert kl.lint([("p.yaml", dep("orders")), ("p.yaml", pod), ("p.yaml", svc("orders"))]) == []


@contextmanager
def _resp(status):
    r = io.BytesIO(b"")
    r.status = status
    yield r


def test_probe() -> None:
    seen = []

    def opener(url, timeout):
        seen.append(url)
        if url.endswith("/payments"):
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", None, None)
        if url.endswith("/down"):
            raise urllib.error.URLError("timed out")
        if url.endswith("/garbage"):
            raise http.client.BadStatusLine("GARBAGE")
        return _resp(200)
    res = kl.probe("k8s-shop-1.us-east-1.elb.amazonaws.com:8080/ignored/path?x=1",
                   ["/orders", "payments", "/down", "/garbage"], opener=opener)
    assert res == {"/orders": 200, "payments": 503, "/down": "error: URLError", "/garbage": "error: BadStatusLine"}
    assert seen[0] == "http://k8s-shop-1.us-east-1.elb.amazonaws.com:8080/orders"
    assert kl.probe("http://[::1]:9/", ["/a"], opener=lambda u, timeout: (seen.append(u), _resp(200))[1]) == {"/a": 200}
    assert seen[-1] == "http://[::1]:9/a"

    def ascii_only(url, timeout):
        url.encode("ascii")  # http.client raises UnicodeEncodeError (a ValueError) on non-ASCII request paths
        return _resp(200)
    assert kl.probe("h:0", ["/é", "/ok"], opener=ascii_only) == {"/é": "error: UnicodeEncodeError", "/ok": 200}
    # bad scheme, empty host, credentials, non-numeric port: ValueError, and no secret in the message
    for bad in ("ftp://x", "http://", "http://admin:s3cret@host/", "http://host:abc/"):
        with pytest.raises(ValueError) as e:
            kl.probe(bad, ["/"], opener=opener)
        assert "s3cret" not in str(e.value)


def test_cli() -> None:
    sink = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, redirect_stdout(sink), redirect_stderr(sink):
        good, bad = os.path.join(tmp, "good.yaml"), os.path.join(tmp, "bad.yaml")
        with open(good, "w", encoding="utf-8") as f:
            yaml.safe_dump_all([dep("orders"), svc("orders"), ing([("/orders", "orders-service")])], f)
        assert kl.main(["lint", good]) == 0
        with open(bad, "w", encoding="utf-8") as f:
            f.write("apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: d}\nspec:\n  template:\n    spec:\n"
                    "      containers:\n      - name: c\n        image: [Enter your image URI]\n")
        assert kl.main(["lint", bad]) == 1
        with open(bad, "w", encoding="utf-8") as f:
            f.write("kind: List\nitems:\n- kind: Deployment\n  metadata: x\n- kind: Service\n  spec: x\n")
        assert kl.main(["lint", bad]) == 0  # odd but parseable: evaluated, no traceback
        # invalid YAML, not Kubernetes objects, nothing at all: exit 2, never "OK"
        for text in ("just: [a, list\n", "- 1\n- 2\n", "kind: List\nitems: [1]\n", "", "# only a comment\n",
                     "kind: List\nitems: []\n"):
            with open(bad, "w", encoding="utf-8") as f:
                f.write(text)
            assert kl.main(["lint", bad]) == 2, text
        assert kl.main(["lint", os.path.join(tmp, "missing.yaml")]) == 2
        assert kl.main(["probe", "ftp://x", "--paths", "/"]) == 2
        assert kl.main(["probe", "http://admin:s3cret@host/", "--paths", "/"]) == 2
    assert "s3cret" not in sink.getvalue()
    with pytest.raises(SystemExit):  # --paths is required: no service names are assumed
        with redirect_stderr(io.StringIO()):
            kl.main(["probe", "host"])


# ---------------------------------------------------------------- end to end: the CLI as a subprocess

import http.server  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

SCRIPT = Path(__file__).with_name("k8s_manifest_lint.py")
FIX = Path("fixtures") / "k8s_manifest_lint"  # relative to cwd = the scripts folder


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, timeout=120)


def test_e2e_lint_clean_shared_ingress_and_invalid_yaml() -> None:
    r = cli("lint", FIX / "app.yaml")
    assert (r.returncode, r.stdout.strip()) == (0, "OK"), r.stdout + r.stderr
    r = cli("lint", FIX / "shared_ingress" / "orders.yaml", FIX / "shared_ingress" / "payments.yaml")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "applying" in r.stdout and "drops paths ['/orders']" in r.stdout
    assert "payments:latest is :latest or untagged" in r.stdout and "replicas 1 (" in r.stdout
    r = cli("lint", FIX / "invalid.yaml")
    assert r.returncode == 2 and "invalid YAML" in r.stderr, r.stderr


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200 if self.path == "/orders" else 302 if self.path == "/login" else 404)
        if self.path == "/login":
            self.send_header("Location", "/orders")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_e2e_probe_against_a_local_http_server() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host = f"127.0.0.1:{server.server_address[1]}"
        r = cli("probe", host, "--paths", "/orders")
        assert (r.returncode, r.stdout.strip()) == (0, "/orders: 200"), r.stdout + r.stderr
        r = cli("probe", host, "--paths", "/orders", "/missing", "/login")
        assert r.returncode == 1 and "/missing: 404" in r.stdout and "/login: 302" in r.stdout, r.stdout
    finally:
        server.shutdown()
    assert cli("probe", "ftp://example.com", "--paths", "/").returncode == 2


def test_deep_yaml_is_bad_input_and_placeholders_are_caught_without_raw(tmp_path) -> None:
    deep = tmp_path / "deep.yaml"
    deep.write_text("a: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
    with redirect_stderr(io.StringIO()):
        assert kl.main(["lint", str(deep)]) == 2
    out = kl.lint([("d.yaml", dep("orders", image="REPLACE_ME:latest"))])  # library call, no raw text
    assert any(s == kl.ERROR and "REPLACE_ME" in m for s, m in out), out
