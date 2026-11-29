"""Tests for reco_data_audit.py on synthetic data, including the CLI run as a subprocess on
fixtures/reco_data_audit/. No AWS calls. Run: python -m pytest -q scripts/test_reco_data_audit.py"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

import reco_data_audit as r  # noqa: E402


def T(rows, labels=None):
    return r.Triples(np.array(rows, dtype=np.int64), None if labels is None else np.array(labels, dtype=float))


def _set(fs):
    return {(f.severity, f.check) for f in fs}


def _run_json(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = r.main(argv + ["--json"])
    return code, {(f["severity"], f["check"]) for f in json.loads(buf.getvalue() or "[]")}


def test_canon_ids():
    for raw in (10, 10.0, "10", "10.0", " 010 ", {"N": "10"}, {"S": "10"}, np.int64(10)):
        assert r.canon(raw) == "10", raw
    assert r.canon("Acme Corp ") == "Acme Corp" and r.canon("2.5") == "2.5"


def test_encoding_range_boundaries_and_hint():
    f = r.check_encoding("train", T([[1, 9724], [999, 3]]), 611, 9724)
    assert _set(f) == {("ERROR", "train.customer_range"), ("ERROR", "train.item_range")}
    assert r.check_encoding("t", T([[0, 0], [2, 2]]), 3, 3) == []                     # depth-1 is valid
    assert _set(r.check_encoding("t", T([[3, 0]]), 3, 3)) == {("ERROR", "t.customer_range")}   # id == depth
    assert _set(r.check_encoding("t", T([[-1, 0]]), 3, 3)) == {("ERROR", "t.customer_range")}  # negative
    one_based = r.check_encoding("t", T([[1, 1], [3, 2]]), 3, 3)
    assert "1-based" in one_based[0].message
    assert r.check_encoding("t", T([[1, 1], [3, 2]]), 4, 4) == []                      # sparse 1..3, depth 4: fine


def test_split_leakage_and_single_class():
    train = T([[1, 10], [1, 11], [2, 12]], [1, 0, 1])
    f = r.check_split(train, T([[1, 10], [2, 13]], [1, 1]))
    assert _set(f) == {("ERROR", "split.leakage"), ("WARN", "split.test_single_class")}
    assert r.check_split(train, T([[2, 13], [2, 14]], [1, 0])) == []
    assert ("WARN", "split.train_single_class") in _set(r.check_split(T([[1, 1]], [0]), T([[2, 2], [2, 3]], [1, 0])))
    neg = r.check_split(T([[0, -1], [0, 2]], [1, 0]), T([[-1, 4], [3, 3]], [1, 0]))   # no key collision
    assert not any(f.check == "split.leakage" for f in neg)
    half = r.check_split(T([[1, 1], [1, 2]], [0.5, 1]), T([[2, 2], [2, 3]], [0.5, 4.5]))
    assert half == []                                                                    # half stars kept as floats


def test_recs_ids_names_and_ddb_json():
    seen = {"1": {"10", "11"}, "2": {"12"}}
    catalog = {"10": "ACM - Acme Corp", "11": "ASW - ASW LLC", "13": "NEW - New Fund"}
    recs = {"1": ["10.0", {"S": "ASW - ASW LLC"}], "2": ["NEW - New Fund"], "3": [], "4": ["Nope Corp"]}
    f = r.check_recs(recs, seen, catalog)
    assert _set(f) == {("HIGH", "recs.already_rated"), ("ERROR", "recs.unknown_item"), ("WARN", "recs.empty")}
    assert "2 of 4" in [x.message for x in f if x.check == "recs.already_rated"][0]
    # same finding when the seen set came from train+test only -> WARN, not HIGH
    assert ("WARN", "recs.already_rated") in _set(r.check_recs(recs, seen, catalog, seen_partial=True))
    # duplicate names: order-independent; any mapped ID counts and the ambiguity is reported
    dup = {"10": "Same", "11": "Same"}
    for s in ({"10"}, {"11"}):
        assert {("HIGH", "recs.already_rated"), ("WARN", "recs.ambiguous_name")} <= _set(
            r.check_recs({"1": ["Same"]}, {"1": s}, dup))
    # names without a catalog cannot be matched to rated IDs
    assert _set(r.check_recs({"1": ["Acme"]}, {"1": {"10"}}, None)) == {("WARN", "recs.unresolved_names")}
    assert ("WARN", "recs.duplicates") in _set(r.check_recs({"1": [10, "10"]}, None, None))


def test_ddb_size_estimate():
    assert r._ddb_size("abc") == 3 and r._ddb_size("日本") == 6          # UTF-8 bytes, not \\u escapes
    assert r._ddb_size(123456) == 4 and r._ddb_size({"N": "10"}) == 2
    assert r._ddb_size([1, 2]) == 3 + 2 * (1 + 2)
    cjk = {"9": ["漢" * 98 + f"{i:03d}" for i in range(1000)]}           # ~297 KB real: below the limit
    assert r.check_recs(cjk, None, None) == []
    big = {"9": ["x" * 1000] * 450}                                       # ~452 KB: over
    assert ("ERROR", "recs.ddb_size") in _set(r.check_recs(big, None, None))


def test_load_formats():
    with tempfile.TemporaryDirectory() as d:
        p = lambda n: os.path.join(d, n)  # noqa: E731
        with open(p("r.csv"), "w", encoding="utf-8-sig", newline="") as fh:
            fh.write("UserId,MovieId,Rating,extra\n1,10.0,4.5,x\n2,011,0.5,y\n")
        t = r.load_triples(p("r.csv"))
        assert t.ids.tolist() == [[1, 10], [2, 11]] and t.labels.tolist() == [4.5, 0.5]
        for bad in ("UserId,MovieId\n1,\n", "UserId,MovieId\n1,2.5\n", "UserId,MovieId,rating\n1,2,nan\n",
                    "a,b\n1,2\n"):
            with open(p("bad.csv"), "w") as fh:
                fh.write(bad)
            try:
                r.load_triples(p("bad.csv"))
                raise AssertionError(bad)
            except ValueError:
                pass
        with open(p("recs.json"), "w") as fh:   # DynamoDB-JSON export shape + duplicate customer rows
            json.dump([{"CustomerId": {"N": "1"}, "recommended": {"L": [{"N": "10"}]}},
                       {"CustomerId": {"N": "1"}, "recommended": {"L": [{"N": "12"}]}}], fh)
        assert r.load_recs(p("recs.json")) == {"1": [{"N": "10"}, {"N": "12"}]}


def test_cli_end_to_end_and_exit_codes():
    with tempfile.TemporaryDirectory() as d:
        p = lambda n: os.path.join(d, n)  # noqa: E731
        train = np.array([[0, 0, 1], [0, 1, 0], [1, 2, 1], [1, 3, 0]])       # in range, both classes
        test = np.array([[0, 4, 1], [1, 4, 0]])
        np.save(p("train.npy"), train)
        np.save(p("test.npy"), test)
        with open(p("recs.json"), "w") as fh:                                 # item 1 was a sampled NEGATIVE
            json.dump([{"CustomerId": {"S": "0"}, "recommended": {"L": [{"N": "1"}]}}], fh)
        base = ["--train", p("train.npy"), "--test", p("test.npy"), "--user-depth", "2", "--item-depth", "5",
                "--recs", p("recs.json")]
        assert _run_json(base) == (0, set())                                  # H1: negatives are not "rated"
        with open(p("ratings.csv"), "w") as fh:
            fh.write("CustomerId,ProductId,rating\n0,1,2\n")
        code, got = _run_json(base + ["--ratings", p("ratings.csv")])
        assert (code, got) == (1, {("HIGH", "recs.already_rated")})            # H2: {"S":"0"} key matched
        np.save(p("obj.npy"), train.astype(object))
        assert r.main(["--train", p("obj.npy")]) == 2                         # pickled: refused without opt-in
        assert _run_json(["--train", p("obj.npy"), "--allow-pickle"]) == (0, {("WARN", "train.dtype")})
        with open(p("junk.npy"), "wb") as fh:
            fh.write(b"not an npy file")
        assert r.main(["--train", p("junk.npy"), "--allow-pickle"]) == 2
        # Deliberate: a harmless raw pickle renamed .npy proves the tool never unpickles non-npy files,
        # even with --allow-pickle (its payload would only create an empty marker directory).
        import pickle
        marker = p("pickle_ran")

        class _Payload:
            def __reduce__(self):
                return (os.makedirs, (marker,))
        with open(p("evil.npy"), "wb") as fh:
            fh.write(pickle.dumps(_Payload()))
        assert r.main(["--train", p("evil.npy"), "--allow-pickle"]) == 2
        assert not os.path.exists(marker)
        np.save(p("empty.npy"), np.empty((0, 3)))
        assert r.main(["--train", p("empty.npy"), "--user-depth", "2"]) == 2
        np.save(p("nan.npy"), np.array([[1.0, np.nan, 1.0]]))
        assert r.main(["--train", p("nan.npy")]) == 2
        assert r.main(["--train", p("missing.npy")]) == 2
        with open(p("bad.json"), "w") as fh:
            fh.write('{"1": "not-a-list"}')
        assert r.main(["--recs", p("bad.json")]) == 2


# ---------------------------------------------------------------- end to end: the CLI as a subprocess

SCRIPT = Path(__file__).resolve().with_name("reco_data_audit.py")
FIX = SCRIPT.parent / "fixtures" / "reco_data_audit"


def _cli(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def test_cli_end_to_end_clean_findings_and_bad_input():
    base = ["--train", FIX / "train.csv", "--test", FIX / "test.csv", "--user-depth", "3",
            "--ratings", FIX / "ratings.csv", "--catalog", FIX / "catalog.csv"]
    ok = _cli(*base, "--item-depth", "5", "--recs", FIX / "recs_unseen.json")
    assert (ok.returncode, ok.stdout.strip()) == (0, "findings=0"), ok.stdout + ok.stderr
    bad = _cli(*base, "--item-depth", "4", "--recs", FIX / "recs_already_rated.json")
    assert bad.returncode == 1 and "findings=3" in bad.stdout
    assert "ERROR train.item_range" in bad.stdout and "HIGH  recs.already_rated: 2 of 4 recommendations" in bad.stdout
    js = _cli(*base, "--item-depth", "5", "--recs", FIX / "recs_already_rated.json", "--json")
    assert js.returncode == 1 and [f["check"] for f in json.loads(js.stdout)] == ["recs.already_rated"]
    scan = _cli("--recs", FIX / "recs_scan_output.json", "--catalog", FIX / "catalog.csv", "--json")
    assert scan.returncode == 0 and json.loads(scan.stdout) == []              # Items unwrapped, not a customer
    broken = _cli("--train", FIX / "non_integer_ids.csv")
    assert broken.returncode == 2 and "is not an integer" in broken.stderr
    assert _cli().returncode == 2                                           # no input at all


def test_scan_output_with_or_without_count_is_unwrapped():
    rows = [{"CustomerId": {"S": "0"}, "recommended": {"L": [{"N": "1"}]}}]
    with tempfile.TemporaryDirectory() as d:
        for doc in ({"Items": rows}, {"Items": rows, "Count": 1, "ScannedCount": 1}):
            path = os.path.join(d, "scan.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            assert r.load_recs(path) == {"0": [{"N": "1"}]}, doc


def test_recs_and_catalog_run_without_numpy():
    # block numpy in a child interpreter, then run the script as __main__
    code = ("import runpy, sys; sys.modules['numpy'] = None; sys.argv = [sys.argv[1]] + sys.argv[2:]; "
            "runpy.run_path(sys.argv[0], run_name='__main__')")

    def run(*args):
        return subprocess.run([sys.executable, "-c", code, str(SCRIPT), *map(str, args)], cwd=SCRIPT.parent,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)
    ok = run("--recs", FIX / "recs_unseen.json", "--catalog", FIX / "catalog.csv")
    assert (ok.returncode, ok.stdout.strip()) == (0, "findings=0"), ok.stdout + ok.stderr
    refused = run("--train", FIX / "train.csv")
    assert refused.returncode == 2 and "numpy is needed" in refused.stderr and "Traceback" not in refused.stderr


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
