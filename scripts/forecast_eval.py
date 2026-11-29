"""Leak-free evaluation of one-step-ahead forecasts against a naive baseline.

A one-step price forecast means little until it beats "tomorrow = today". Three mistakes hide a model that
loses to that baseline: a scaler fit on the whole series, features computed from the value being predicted,
and no naive forecast to compare with.

- `chrono_split`: the last `test_len` points are the test set; a time series is never shuffled.
- `MinMax`: a min-max scaler fit on the training slice only; `out_of_range` is the share of test points
  outside the training range.
- `windows`: LSTM framing, X[i] = y[i:i+window] and target y[i+window].
- `naive_one_step` / `metrics`: the persistence forecast, and RMSE, MAE, MAPE and MASE (MAE over the
  in-sample naive MAE; below 1 beats naive). NaN or inf raises ValueError, so bad data is never scored.
- `leaky_features`: names of feature columns that use the target of their own day or a later day. It bumps
  one price up and down and flags any column that moves on that day or before it.
- `example_features` / `example_features_shifted`: a common lag, diff and rolling-mean feature set (two of
  its columns leak) and the same features built from days up to t-1.
- CLI: prints naive and model metrics. With `--pred`, exits 1 when the model doesn't beat naive on RMSE
  (strictly), so it can gate a model registry approval or a CI step.

Python 3.10+, numpy and pandas (pyarrow or fastparquet only for .parquet input). Test: python -m pytest -q
test_forecast_eval.py

    python forecast_eval.py prices.csv --col close --test 90
    python forecast_eval.py prices.csv --col close --test 90 --pred preds.csv --pred-col predicted

Exit codes: 0 the model beats naive (or no model given), 1 it does not, 2 bad arguments, unreadable input,
NaN values or a length mismatch.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Callable

try:
    import numpy as np
    import pandas as pd
except ImportError as _missing:  # the CLI reports this as exit 2 instead of a traceback (exit 1)
    np = pd = None
    _IMPORT_ERROR: ImportError | None = _missing
else:
    _IMPORT_ERROR = None


def _finite(x, name: str):
    a = np.asarray(x, float).ravel()
    if a.size == 0 or not np.isfinite(a).all():
        raise ValueError(f"{name} is empty or contains NaN/inf")
    return a


@dataclass(frozen=True)
class MinMax:
    """Min-max scaler fit on the training slice only."""

    lo: float
    hi: float

    @classmethod
    def fit(cls, train) -> MinMax:
        a = _finite(train, "train")
        lo, hi = float(a.min()), float(a.max())
        if hi <= lo:
            raise ValueError("training series is constant; min-max scaling is undefined")
        return cls(lo, hi)

    def transform(self, x):
        return (np.asarray(x, float) - self.lo) / (self.hi - self.lo)

    def inverse(self, x):
        return np.asarray(x, float) * (self.hi - self.lo) + self.lo


def chrono_split(y, test_len: int):
    """-> (train, test): the last test_len points are the test set."""
    a = np.asarray(y, float)
    if not 0 < test_len < len(a):
        raise ValueError(f"test_len must be in 1..{len(a) - 1}, got {test_len}")
    return a[:-test_len], a[-test_len:]


def windows(y, window: int):
    """-> (X, target): X[i] = y[i:i+window] with shape (n, window, 1), target[i] = y[i+window]."""
    a = np.asarray(y, float)
    if not 0 < window < len(a):
        raise ValueError(f"window must be in 1..{len(a) - 1}, got {window}")
    x = np.lib.stride_tricks.sliding_window_view(a, window)[:-1]
    return x[..., None], a[window:]


def naive_one_step(train, test):
    """Persistence forecast: the prediction for day t is the actual value of day t-1."""
    return np.concatenate(([np.asarray(train, float)[-1]], np.asarray(test, float)[:-1]))


def metrics(actual, pred, train) -> dict[str, float]:
    """RMSE, MAE, MAPE (%, zero actuals skipped) and MASE (MAE / in-sample naive MAE)."""
    a, p, tr = _finite(actual, "actual"), _finite(pred, "pred"), _finite(train, "train")
    if a.shape != p.shape:
        raise ValueError(f"actual has {a.size} points, pred has {p.size}")
    err = a - p
    nz = a != 0
    mae = float(np.mean(np.abs(err)))
    scale = float(np.mean(np.abs(np.diff(tr)))) if tr.size > 1 else 0.0
    return {
        "rmse": float(np.sqrt(np.mean(err**2))),
        "mae": mae,
        "mape": float(100 * np.mean(np.abs(err[nz] / a[nz]))) if nz.any() else float("nan"),
        "mase": mae / scale if scale > 0 else float("nan"),
    }


def out_of_range(train, test) -> float:
    """Share of test points outside the training min..max. Above 0 means a whole-series scaler would have
    seen test information, and a train-only scaler sends those inputs outside 0..1."""
    tr, te = _finite(train, "train"), _finite(test, "test")
    return float(np.mean((te < tr.min()) | (te > tr.max())))


def _features(feature_fn: Callable, a) -> tuple[list[str], object]:
    out = pd.DataFrame(feature_fn(pd.Series(a)))  # a returned Series becomes one column
    if len(out) != a.size:
        raise ValueError("feature_fn must return one row per input row (no dropna)")
    return [str(c) for c in out.columns], out.to_numpy(float)


def leaky_features(feature_fn: Callable, y) -> list[str]:
    """Feature columns that use the target of their own day or a later day.

    feature_fn takes a pd.Series of targets and returns features only (not the target), one row per input
    row. It bumps y[k] (k = the middle) up and down and flags a column if any row <= k moves: row k moving
    is a same-day leak (diff, a rolling window that includes t), an earlier row moving is look-ahead
    (shift(-1)). It repeats the bump on the last value, for features that use y[-1] directly. Rows after k
    may move legitimately (lags). Blind spot: a feature that depends on y[t] only through NaN-ness."""
    a = _finite(y, "y")
    if a.size < 3:
        raise ValueError("y needs at least 3 values")
    k = a.size // 2
    cols, base = _features(feature_fn, a)
    if np.isnan(base[k]).any():
        raise ValueError(f"features are NaN at row {k}; pass a series longer than twice the widest window")
    leaky = np.zeros(len(cols), bool)
    step = float(np.ptp(a))  # a bump bigger than the series' range moves past any window min or max
    for j in (k, a.size - 1):
        for sign in (1.0, -1.0):  # both directions catch min/max-style features
            b = a.copy()
            b[j] += sign * (step + abs(a[j]) + 1.0)
            moved = _features(feature_fn, b)[1]
            # exact: a causal row is bit-identical, and a tolerance hides small moves on long series
            same = np.isclose(base[: j + 1], moved[: j + 1], rtol=0, atol=0, equal_nan=True)
            leaky |= (~same).any(axis=0)
    return [c for c, bad in zip(cols, leaky) if bad]


def example_features(s):
    """diff, lags 1 to 5 and a 14-day rolling mean. diff and rolling use y[t], so they leak."""
    lags = {f"t-{i}": s.shift(i) for i in range(5, 0, -1)}
    return pd.DataFrame({"diff": s.diff(), **lags, "rolling": s.rolling(window=14).mean()})


def example_features_shifted(s):
    """The same features, built only from days up to t-1."""
    return example_features(s.shift(1))


def _read(path: str):
    return pd.read_parquet(path) if path.endswith(".parquet") else pd.read_csv(path)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Compare one-step forecasts with the naive forecast.")
    ap.add_argument("prices", help="CSV or parquet with the full series, oldest first")
    ap.add_argument("--col", required=True, help="column that holds the series")
    ap.add_argument("--test", type=int, required=True, help="number of final points held out")
    ap.add_argument("--pred", help="CSV or parquet with one model prediction per test point, in order")
    ap.add_argument("--pred-col", help="prediction column in --pred (required with --pred)")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    args = ap.parse_args(argv)
    if (args.pred is None) != (args.pred_col is None):  # an empty $PRED in CI must not skip the gate
        ap.error("--pred and --pred-col go together")
    if _IMPORT_ERROR is not None:
        print(f"error: needs numpy and pandas ({_IMPORT_ERROR})", file=sys.stderr)
        return 2
    try:
        y = _read(args.prices)[args.col].to_numpy(float)
        train, test = chrono_split(y, args.test)
        rows = {"naive": metrics(test, naive_one_step(train, test), train)}
        if args.pred is not None:
            rows["model"] = metrics(test, _read(args.pred)[args.pred_col].to_numpy(float), train)
        share = out_of_range(train, test)
    except (OSError, KeyError, ValueError, TypeError, ImportError) as exc:  # 1 is reserved for "loses to naive"
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"train={len(train)} test={len(test)} test outside train range={share:.0%}")
    for name, m in rows.items():
        print(f"{name:6s} " + " ".join(f"{k}={v:.4f}" for k, v in m.items()))
    if "model" not in rows:
        return 0
    beats = rows["model"]["rmse"] < rows["naive"]["rmse"]
    print("model beats naive on RMSE" if beats else "model does NOT beat naive on RMSE")
    return 0 if beats else 1


if __name__ == "__main__":
    sys.exit(main())
