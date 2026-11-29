"""Tests for forecast_eval.py: unit tests, regression tests for review findings, and the CLI end to end as a
subprocess on fixtures/forecast_eval/. Offline. Run: python -m pytest -q test_forecast_eval.py"""

import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

import forecast_eval as t  # noqa: E402  (after the skips, so a missing numpy skips instead of failing)

SCRIPTS = Path(__file__).resolve().parent
SCRIPT = SCRIPTS / "forecast_eval.py"
FIX = Path("fixtures") / "forecast_eval"  # relative to SCRIPTS, the subprocess cwd


def test_split_and_windows():
    y = np.arange(40.0)
    train, test = t.chrono_split(y, 10)
    assert train[-1] == 29 and test[0] == 30
    x, target = t.windows(y, 30)
    assert x.shape == (10, 30, 1) and target.tolist() == list(range(30, 40))
    assert x[0, :, 0].tolist() == list(range(30)) and x[-1, -1, 0] == 38
    for bad in (0, 40):
        with pytest.raises(ValueError):
            t.chrono_split(y, bad)
    with pytest.raises(ValueError):
        t.windows(y, 40)


def test_naive_and_metrics_hand_computed():
    train, test = np.array([1.0, 3.0, 2.0, 6.0]), np.array([5.0, 8.0])
    naive = t.naive_one_step(train, test)
    assert naive.tolist() == [6.0, 5.0]  # the last train value, then test[0]
    m = t.metrics(test, naive, train)  # errors -1 and +3
    assert math.isclose(m["rmse"], math.sqrt(5))
    assert math.isclose(m["mae"], 2.0)
    assert math.isclose(m["mape"], 28.75)  # 100 * mean(1/5, 3/8)
    assert math.isclose(m["mase"], 6 / 7)  # 2 / mean(|2|, |-1|, |4|)
    assert t.metrics(test.reshape(1, -1), test.reshape(1, -1), train)["rmse"] == 0  # a (1, n) shape is fine
    assert math.isnan(t.metrics(test, naive, np.ones(4))["mase"])  # constant train: no scale
    assert math.isnan(t.metrics(np.zeros(2), naive, train)["mape"])  # all-zero actuals
    for args in ((test, test[:-1], train), (np.array([5.0, np.nan]), naive, train),
                 (test, np.array([np.inf, 5.0]), train)):
        with pytest.raises(ValueError):
            t.metrics(*args)


def test_minmax_fits_on_train_only():
    s = t.MinMax.fit(np.array([0.0, 10.0]))
    assert s.transform(np.array([20.0]))[0] == 2.0
    assert np.allclose(s.inverse(s.transform(np.array([3.0, 7.0]))), [3.0, 7.0])
    assert t.out_of_range(np.array([0.0, 10.0]), np.array([5.0, 20.0, -1.0, 9.0])) == 0.5
    for bad in (np.ones(5), np.array([0.0, np.nan, 3.0])):
        with pytest.raises(ValueError):
            t.MinMax.fit(bad)


def test_leaky_features():
    y = np.random.default_rng(0).normal(100, 5, 60)
    assert sorted(t.leaky_features(t.example_features, y)) == ["diff", "rolling"]
    assert t.leaky_features(t.example_features_shifted, y) == []
    assert t.leaky_features(lambda s: pd.DataFrame({"lead": s.shift(-1)}), y) == ["lead"]  # look-ahead
    assert t.leaky_features(lambda s: pd.DataFrame({"mn": s.rolling(5).min()}), y) == ["mn"]  # needs the down-bump
    assert t.leaky_features(lambda s: pd.DataFrame({"mx": s.shift(1).rolling(5).max()}), y) == []
    assert t.leaky_features(lambda s: s.diff().rename("d"), y) == ["d"]  # a Series return
    assert t.leaky_features(lambda s: pd.DataFrame({"r": s.shift(1) / s.iloc[-1]}), y) == ["r"]  # needs the tail bump
    with pytest.raises(ValueError):
        t.leaky_features(t.example_features, np.r_[y[:-1], np.nan])
    with pytest.raises(ValueError):
        t.leaky_features(t.example_features, y[:20])  # rolling(14) is NaN at the middle row
    with pytest.raises(ValueError):
        t.leaky_features(lambda s: t.example_features(s).dropna(), y)  # rows misaligned


# ------------------------------------------------------------------ regression tests for review findings

def test_small_moves_on_a_long_series_are_still_leaks():
    """A tolerance hid an expanding mean's tiny same-day move once the series was long and its level high."""
    y = 1e6 + np.random.default_rng(2).normal(0, 1, 300_000)
    assert t.leaky_features(lambda s: pd.DataFrame({"em": s.expanding().mean()}), y) == ["em"]
    assert t.leaky_features(lambda s: pd.DataFrame({"em": s.shift(1).expanding().mean()}), y) == []


def test_bump_clears_a_swinging_series_window_max():
    """A bump of |y|+1 left 1 below a neighbouring 10, so a rolling max that includes y[t] looked causal."""
    y = np.array([10.0, 1.0] * 31)
    assert t.leaky_features(lambda s: pd.DataFrame({"mx": s.rolling(2).max()}), y) == ["mx"]
    assert t.leaky_features(lambda s: pd.DataFrame({"mx": s.shift(1).rolling(2).max()}), y) == []


def test_empty_pred_path_is_bad_input_not_a_pass():
    """An unset $PRED in CI gave --pred "" and skipped the gate with exit 0."""
    prices = str(SCRIPTS / FIX / "prices.csv")
    assert t.main([prices, "--col", "close", "--test", "20", "--pred", "", "--pred-col", "predicted"]) == 2
    with pytest.raises(SystemExit) as exc:
        t.main([prices, "--col", "close", "--test", "20", "--pred-col", "predicted"])  # was ignored, exit 0
    assert exc.value.code == 2


# ------------------------------------------------------------------ in-process CLI

@pytest.fixture()
def files():
    y = np.cumsum(np.random.default_rng(1).normal(0, 1, 120)) + 100
    with tempfile.TemporaryDirectory() as d:
        p = {n: os.path.join(d, n) for n in ("p.csv", "nan.csv", "good.csv", "bad.csv", "tie.csv", "short.csv",
                                             "text.csv", "good.parquet")}
        pd.DataFrame({"close": y}).to_csv(p["p.csv"], index=False)
        pd.DataFrame({"close": np.r_[y[:-5], np.nan, y[-4:]]}).to_csv(p["nan.csv"], index=False)
        pd.DataFrame({"predicted": y[-20:]}).to_csv(p["good.csv"], index=False)  # perfect
        pd.DataFrame({"predicted": y[-20:] + 50}).to_csv(p["bad.csv"], index=False)  # far off
        pd.DataFrame({"predicted": y[-21:-1]}).to_csv(p["tie.csv"], index=False)  # equals naive
        pd.DataFrame({"predicted": y[-19:]}).to_csv(p["short.csv"], index=False)
        pd.DataFrame({"predicted": ["n/a"] * 20}).to_csv(p["text.csv"], index=False)
        yield y, p


def test_cli_exit_codes(files):
    y, p = files
    run = lambda *a: t.main([p["p.csv"], "--col", "close", "--test", "20", *a])  # noqa: E731
    assert run() == 0
    assert run("--pred", p["good.csv"], "--pred-col", "predicted") == 0
    assert run("--pred", p["bad.csv"], "--pred-col", "predicted") == 1
    assert run("--pred", p["tie.csv"], "--pred-col", "predicted") == 1  # equal to naive is not a win
    assert run("--pred", p["short.csv"], "--pred-col", "predicted") == 2
    assert run("--pred", p["text.csv"], "--pred-col", "predicted") == 2
    assert run("--pred", p["good.csv"], "--pred-col", "nope") == 2
    assert run("--pred", os.path.join(os.path.dirname(p["p.csv"]), "missing.csv"), "--pred-col", "predicted") == 2
    assert t.main([p["nan.csv"], "--col", "close", "--test", "20"]) == 2  # NaN is bad input, not a pass
    assert t.main([p["p.csv"], "--col", "close", "--test", "500"]) == 2
    assert t.main([p["p.csv"], "--col", "nope", "--test", "20"]) == 2


def test_cli_arguments_are_explicit(files):
    _, p = files
    for argv in ([p["p.csv"], "--test", "20"], [p["p.csv"], "--col", "close"],
                 [p["p.csv"], "--col", "close", "--test", "20", "--pred", p["good.csv"]]):
        with pytest.raises(SystemExit) as exc:
            t.main(argv)
        assert exc.value.code == 2


def test_cli_parquet(files):
    y, p = files
    try:
        pd.DataFrame({"predicted": y[-20:]}).to_parquet(p["good.parquet"])
    except ImportError:
        pytest.skip("parquet needs pyarrow or fastparquet")
    assert t.main([p["p.csv"], "--col", "close", "--test", "20", "--pred", p["good.parquet"],
                   "--pred-col", "predicted"]) == 0


def test_missing_numpy_is_exit_2(files, monkeypatch, capsys):
    _, p = files
    monkeypatch.setattr(t, "_IMPORT_ERROR", ImportError("No module named 'numpy'"))
    assert t.main([p["p.csv"], "--col", "close", "--test", "20"]) == 2
    assert "numpy and pandas" in capsys.readouterr().err


# ------------------------------------------------------------------ end to end: the script as a subprocess

def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(PYTHONDONTWRITEBYTECODE="1", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    return subprocess.run([sys.executable, str(SCRIPT), str(FIX / "prices.csv"), "--col", "close", "--test", "20",
                           *args], cwd=SCRIPTS, env=env, capture_output=True, text=True, timeout=120)


def test_e2e_model_that_beats_naive_passes():
    r = cli("--pred", str(FIX / "pred_beats_naive.csv"), "--pred-col", "predicted")
    assert r.returncode == 0, r.stderr
    assert "train=40 test=20" in r.stdout and "model beats naive on RMSE" in r.stdout
    assert r.stdout.count("rmse=") == 2


def test_e2e_model_that_loses_to_naive_is_a_finding():
    r = cli("--pred", str(FIX / "pred_loses_to_naive.csv"), "--pred-col", "predicted")
    assert r.returncode == 1, r.stderr
    assert "model does NOT beat naive on RMSE" in r.stdout


def test_e2e_bad_input_and_bad_arguments_exit_2():
    r = cli("--pred", str(FIX / "pred_too_short.csv"), "--pred-col", "predicted")
    assert r.returncode == 2 and "actual has 20 points, pred has 19" in r.stderr
    r = cli("--pred", str(FIX / "pred_beats_naive.csv"))
    assert r.returncode == 2 and "--pred and --pred-col go together" in r.stderr


def test_e2e_naive_only():
    r = cli()
    assert r.returncode == 0 and r.stdout.startswith("train=40 test=20") and "model" not in r.stdout
