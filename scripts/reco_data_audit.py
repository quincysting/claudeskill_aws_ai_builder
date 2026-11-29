"""Audit a custom recommender's (NCF-style) training data and its recommendation output before the output
reaches customers. It catches the usual ways such a pipeline looks fine and isn't:
- raw IDs one-hot encoded with depth = the count of unique IDs, so every ID at or above that depth becomes
  an all-zero vector;
- a test set of each customer's latest ratings, all label 1, whose already-rated products are then written
  back as "recommendations";
- .npy files saved as pickled object arrays, which a container with another numpy major can't load.

Functions: `load_triples` (.npy or CSV -> Triples), `check_encoding`, `check_split`, `load_recs`,
`load_catalog`, `check_recs`, `seen_items`, `canon` (one spelling per ID).

Checks (ERROR/HIGH fail the run, WARN is advisory):
  ERROR  IDs outside [0, depth) for one-hot/embedding inputs (all-zero / invalid); hint when IDs look 1-based
  ERROR  train/test leakage: (customer, item) pairs present in both
  ERROR  recommended item not in the catalog (by ID or by name)
  ERROR  a customer's item exceeds the DynamoDB 400 KB limit (estimated with DynamoDB's sizing rules)
  HIGH   recommendations contain items the customer already rated (from --ratings; WARN when inferred
         from the positive rows of train+test, which is only a partial history)
  WARN   single-class labels; pickled .npy (needs --allow-pickle); ambiguous product names; names that
         cannot be resolved without --catalog; duplicate items in a list; empty lists

Inputs: .npy (N x 2/3: customer, item[, label]) or CSV with a header (customer/item[/label] column names).
IDs must be integers (10, "10", "10.0" and "010" all mean 10); labels may be fractional (half-star ratings).
Recommendations JSON: {"<customer>": [items]} or [{"CustomerId": .., "recommended": [..]}], plain or
DynamoDB-JSON ({"S": ..}, {"N": ..}, {"L": [...]}, {"SS"/"NS": [...]}), or `aws dynamodb scan` output
({"Items": [...]}, with or without Count). Catalog CSV: ProductId,ProductName.

A raw pickle renamed .npy is never unpickled, even with --allow-pickle: the file must start with the
\\x93NUMPY header.

    python reco_data_audit.py --train train.npy --test test.npy --user-depth 611 --item-depth 9724
    python reco_data_audit.py --recs recs.json --ratings ratings.csv --catalog products.csv --json

Exit 0 = no ERROR/HIGH, 1 = findings, 2 = bad arguments or bad input. Python 3.10+, standard library; numpy
only for --train, --test and --ratings (exit 2 with a message without it). No AWS calls. Test: python -m pytest -q scripts/test_reco_data_audit.py
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass

try:
    import numpy as np
except ImportError:   # --recs with --catalog runs without numpy; main() refuses the array inputs instead
    np = None

DDB_ITEM_LIMIT = 400 * 1024
CUST_COLS = ("customerid", "customer_id", "userid", "user_id", "user", "customer")
ITEM_COLS = ("productid", "product_id", "itemid", "item_id", "item", "product", "movieid")
LABEL_COLS = ("rating", "label", "y", "target")
FAILING = {"ERROR", "HIGH"}


@dataclass(frozen=True)
class Finding:
    severity: str
    check: str
    message: str


@dataclass(frozen=True)
class Triples:
    ids: np.ndarray            # N x 2 int64: customer, item
    labels: np.ndarray | None  # N float64, or None
    pickled: bool = False


def canon(x) -> str:
    """One spelling per ID: unwrap DynamoDB-JSON scalars, 10 / 10.0 / '10.0' / '010' -> '10'; else stripped text."""
    if isinstance(x, dict) and len(x) == 1 and next(iter(x)) in ("S", "N"):
        x = next(iter(x.values()))
    if isinstance(x, bool):
        return str(x)
    if isinstance(x, int) or (np is not None and isinstance(x, np.integer)):
        return str(int(x))
    s = str(x).strip()
    if re.fullmatch(r"[+-]?\d+", s):
        return str(int(s))
    try:
        f = float(s)
    except ValueError:
        return s
    return str(int(f)) if math.isfinite(f) and f.is_integer() and abs(f) < 2**53 else s


def _int_id(v, where: str) -> int:
    s = canon(v)
    if not re.fullmatch(r"-?\d+", s):
        raise ValueError(f"{where}: ID {v!r} is not an integer")
    return int(s)


def _label(v, where: str) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: label {v!r} is not a number") from exc
    if not math.isfinite(f):
        raise ValueError(f"{where}: label {v!r} is not finite")
    return f


def load_triples(path: str, allow_pickle: bool = False) -> Triples:
    pickled = False
    if path.lower().endswith(".npy"):
        try:
            arr = np.load(path, allow_pickle=False)
        except ValueError as exc:
            with open(path, "rb") as fh:
                is_npy = fh.read(6) == b"\x93NUMPY"   # a raw pickle renamed .npy must never reach pickle.load
            if not is_npy or "allow_pickle" not in str(exc):
                raise ValueError(f"{path}: not a readable .npy file ({exc})") from exc
            if not allow_pickle:
                raise ValueError(f"{path} is a pickled object array; loading it executes pickle code. Re-save it "
                                 "with .astype('int64'), or pass --allow-pickle for a file you produced") from exc
            arr = np.load(path, allow_pickle=True)  # explicit opt-in: trusted file only
            pickled = True
        arr = np.asarray(arr)
        if arr.ndim != 2 or arr.shape[1] < 2 or arr.shape[0] == 0:
            raise ValueError(f"{path}: expected a non-empty N x 2/3 array, got shape {arr.shape}")
        ids = np.empty((arr.shape[0], 2), dtype=np.int64)
        if arr.dtype.kind in "iu":
            ids[:] = arr[:, :2]
        else:
            for r in range(arr.shape[0]):
                for c in (0, 1):
                    ids[r, c] = _int_id(arr[r, c], f"{path} row {r}")
        labels = None
        if arr.shape[1] >= 3:
            labels = np.array([_label(v, f"{path} row {r}") for r, v in enumerate(arr[:, 2])], dtype=float)
        return Triples(ids, labels, pickled or arr.dtype == object)
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = {c.lower().strip(): c for c in reader.fieldnames or []}
        cc = next((cols[c] for c in CUST_COLS if c in cols), None)
        ic = next((cols[c] for c in ITEM_COLS if c in cols), None)
        lc = next((cols[c] for c in LABEL_COLS if c in cols), None)
        if not cc or not ic:
            raise ValueError(f"{path}: need customer and item columns, got {reader.fieldnames}")
        ids, labels = [], []
        for n, row in enumerate(reader, start=2):
            where = f"{path} line {n}"
            if row.get(cc) in (None, "") or row.get(ic) in (None, ""):
                raise ValueError(f"{where}: missing customer or item")
            ids.append((_int_id(row[cc], where), _int_id(row[ic], where)))
            if lc:
                labels.append(_label(row.get(lc), where))
    if not ids:
        raise ValueError(f"{path}: no rows")
    return Triples(np.array(ids, dtype=np.int64), np.array(labels, dtype=float) if lc else None)


def check_encoding(name: str, t: Triples, user_depth: int | None, item_depth: int | None) -> list[Finding]:
    out = []
    if t.pickled:
        out.append(Finding("WARN", f"{name}.dtype", "pickled object array: not portable between numpy 1.x and 2.x "
                           "and loading it runs pickle; save with .astype('int64')"))
    for col, depth, what in ((0, user_depth, "customer"), (1, item_depth, "item")):
        if depth is None:
            continue
        ids = t.ids[:, col]
        bad = (ids < 0) | (ids >= depth)
        if bad.any():
            hint = (" IDs look 1-based (min 1, max == depth): use depth = max + 1 or subtract 1"
                    if ids.min() >= 1 and ids.max() == depth else
                    " Re-index IDs to 0..n-1 and keep the mapping for serving")
            out.append(Finding("ERROR", f"{name}.{what}_range", f"{bad.mean():.1%} of rows have {what} IDs outside "
                               f"[0, {depth}) (min {ids.min()}, max {ids.max()}); one-hot/embedding sees them as "
                               f"all-zero/invalid.{hint}"))
    return out


def _pair_keys(ids: np.ndarray, width: int) -> np.ndarray:
    return ids[:, 0].astype(np.int64) * width + ids[:, 1].astype(np.int64)


def check_split(train: Triples, test: Triples) -> list[Finding]:
    out = []
    if (train.ids >= 0).all() and (test.ids >= 0).all() and max(train.ids.max(), test.ids.max()) < 2**31:
        width = int(max(train.ids[:, 1].max(), test.ids[:, 1].max())) + 1
        leaked = int(np.isin(_pair_keys(test.ids, width), _pair_keys(train.ids, width)).sum())
    else:  # negative or huge IDs: exact tuple match, no key arithmetic
        tr = set(map(tuple, train.ids.tolist()))
        leaked = sum(tuple(p) in tr for p in test.ids.tolist())
    if leaked:
        out.append(Finding("ERROR", "split.leakage", f"{leaked} of {len(test.ids)} test pairs also appear in train"))
    for name, t in (("train", train), ("test", test)):
        if t.labels is not None and len(np.unique(t.labels)) < 2:
            out.append(Finding("WARN", f"split.{name}_single_class", f"{name} labels are all "
                               f"{np.unique(t.labels).tolist()}: accuracy/AUC is meaningless; add sampled "
                               "negatives or rank all unseen candidates"))
    return out


def _unwrap_list(v):
    if isinstance(v, dict) and len(v) == 1:
        k, inner = next(iter(v.items()))
        if k in ("L", "SS", "NS") and isinstance(inner, list):
            return inner
    return v


def load_recs(path: str) -> dict[str, list]:
    with open(path, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and isinstance(data.get("Items"), list):   # aws dynamodb scan output
        data = data["Items"]
    pairs = []
    if isinstance(data, dict):
        pairs = list(data.items())
    elif isinstance(data, list):
        for row in data:
            if not isinstance(row, dict):
                raise ValueError("recommendation rows must be objects")
            key = next((row[k] for k in row if k.lower() in CUST_COLS), None)
            val = next((row[k] for k in row if k.lower() in ("recommended", "recommendations", "items")), None)
            if key is None or val is None:
                raise ValueError(f"row without customer/recommended fields: {sorted(row)}")
            pairs.append((key, val))
    else:
        raise ValueError("recommendations must be a JSON object or list")
    recs: dict[str, list] = defaultdict(list)
    for key, val in pairs:
        val = _unwrap_list(val)
        if not isinstance(val, list):
            raise ValueError(f"customer {canon(key)}: recommendations must be a list")
        recs[canon(key)].extend(val)   # duplicate customer rows are merged
    return dict(recs)


def load_catalog(path: str) -> dict[str, str]:
    """canonical ProductId -> stripped ProductName."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = {c.lower().strip(): c for c in reader.fieldnames or []}
        ic = next((cols[c] for c in ITEM_COLS if c in cols), None)
        nc = cols.get("productname") or cols.get("name") or cols.get("title")
        if not ic or not nc:
            raise ValueError(f"{path}: need ProductId and ProductName columns")
        return {canon(r[ic]): (r[nc] or "").strip() for r in reader if r.get(ic) not in (None, "")}


def _ddb_size(v) -> int:
    """Approximate DynamoDB attribute-value size (strings UTF-8, numbers ~digits/2+1, lists 3 + 1/element)."""
    if isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ("S", "N"):
        k, v = next(iter(v.items()))
        if k == "N":
            v = float(v) if not re.fullmatch(r"[+-]?\d+", str(v)) else int(v)
    if isinstance(v, bool):
        return 1
    if isinstance(v, (int, float)):
        digits = re.sub(r"[^0-9]", "", repr(v)).strip("0") or "0"
        return (len(digits) + 1) // 2 + 1
    if isinstance(v, list):
        return 3 + sum(1 + _ddb_size(x) for x in v)
    return len(str(v).encode("utf-8"))


def check_recs(recs: dict[str, list], seen: dict[str, set] | None, catalog: dict[str, str] | None,
               seen_partial: bool = False) -> list[Finding]:
    out = []
    by_name: dict[str, set] = defaultdict(set)
    for pid, name in (catalog or {}).items():
        by_name[name].add(pid)
    ambiguous = {n for n, ids in by_name.items() if len(ids) > 1}
    unknown, unresolved, amb_used = set(), 0, set()
    seen_hits, total, too_big, empty, dupes = 0, 0, [], [], []
    for cust, items in recs.items():
        if not items:
            empty.append(cust)
        size = len("CustomerId") + _ddb_size(cust) + len("recommended") + _ddb_size(items)
        if size > DDB_ITEM_LIMIT:
            too_big.append((cust, size))
        names = [canon(i) for i in items]
        if len(set(names)) < len(names):
            dupes.append(cust)
        for item in names:
            total += 1
            if catalog is not None and item in catalog:
                ids = {item}
            elif item in by_name:
                ids = by_name[item]
                if item in ambiguous:
                    amb_used.add(item)
            else:
                ids = {item}
                if catalog is not None:
                    unknown.add(item)
                elif not re.fullmatch(r"-?\d+", item):
                    unresolved += 1
            if seen is not None and ids & seen.get(cust, set()):
                seen_hits += 1
    if unknown:
        out.append(Finding("ERROR", "recs.unknown_item", f"{len(unknown)} recommended items not in the catalog, "
                           f"e.g. {sorted(unknown)[:3]}"))
    if too_big:
        out.append(Finding("ERROR", "recs.ddb_size", f"{len(too_big)} customers exceed the 400 KB DynamoDB item "
                           f"limit (estimated), e.g. {too_big[0]}; keep top-K"))
    if seen_hits:
        sev, src = ("WARN", " (seen-items inferred from positive train/test rows only; pass --ratings)") \
            if seen_partial else ("HIGH", "")
        out.append(Finding(sev, "recs.already_rated", f"{seen_hits} of {total} recommendations are items the "
                           f"customer already rated; score unseen candidates instead{src}"))
    if unresolved and seen is not None:
        out.append(Finding("WARN", "recs.unresolved_names", f"{unresolved} recommended names cannot be matched to "
                           "rated IDs without --catalog; already-rated check incomplete"))
    if amb_used:
        out.append(Finding("WARN", "recs.ambiguous_name", f"{len(amb_used)} recommended names map to several "
                           f"product IDs, e.g. {sorted(amb_used)[:3]}; store IDs and resolve names at read time"))
    if dupes:
        out.append(Finding("WARN", "recs.duplicates", f"{len(dupes)} customers have duplicate items in their list"))
    if empty:
        out.append(Finding("WARN", "recs.empty", f"{len(empty)} customers have an empty recommendation list"))
    return out


def seen_items(ts: list[Triples], positives_only: bool) -> dict[str, set]:
    seen: dict[str, set] = defaultdict(set)
    for t in ts:
        mask = (t.labels > 0) if (positives_only and t.labels is not None) else np.ones(len(t.ids), dtype=bool)
        for c, i in t.ids[mask].tolist():
            seen[str(c)].add(str(i))
    return seen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit recommender training data and recommendation output.")
    ap.add_argument("--train", help="training triples (.npy or CSV)")
    ap.add_argument("--test", help="test triples (.npy or CSV)")
    ap.add_argument("--user-depth", type=int, help="one-hot depth / embedding size for customers")
    ap.add_argument("--item-depth", type=int, help="one-hot depth / embedding size for items")
    ap.add_argument("--ratings", help="all observed interactions (CSV/.npy) to detect already-rated recommendations")
    ap.add_argument("--recs", help="recommendations JSON")
    ap.add_argument("--catalog", help="catalog CSV with ProductId,ProductName")
    ap.add_argument("--allow-pickle", action="store_true", help="load pickled object .npy files (trusted files only)")
    ap.add_argument("--json", action="store_true", help="print findings as JSON")
    args = ap.parse_args(argv)
    if not any((args.train, args.test, args.recs)):
        ap.error("give at least one of --train, --test, --recs")
    if np is None and any((args.train, args.test, args.ratings)):
        print("error: numpy is needed for --train, --test and --ratings (pip install numpy)", file=sys.stderr)
        return 2
    findings: list[Finding] = []
    try:
        train = load_triples(args.train, args.allow_pickle) if args.train else None
        test = load_triples(args.test, args.allow_pickle) if args.test else None
        for name, t in (("train", train), ("test", test)):
            if t is not None:
                findings += check_encoding(name, t, args.user_depth, args.item_depth)
        if train is not None and test is not None:
            findings += check_split(train, test)
        if args.recs:
            if args.ratings:
                seen, partial = seen_items([load_triples(args.ratings, args.allow_pickle)], False), False
            elif train is not None or test is not None:
                seen, partial = seen_items([t for t in (train, test) if t is not None], True), True
            else:
                seen, partial = None, False
            catalog = load_catalog(args.catalog) if args.catalog else None
            findings += check_recs(load_recs(args.recs), seen, catalog, partial)
    except Exception as exc:  # any malformed input -> exit 2 with a message, never a traceback
        print(f"error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 2
    order = {"ERROR": 0, "HIGH": 1, "WARN": 2}
    findings.sort(key=lambda f: (order.get(f.severity, 9), f.check))
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.severity:5} {f.check}: {f.message}")
        print(f"findings={len(findings)}")
    return 1 if any(f.severity in FAILING for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
