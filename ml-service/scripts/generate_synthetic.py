"""Leak-free synthetic training rows, and the test of whether they help.

Run:
    python -m scripts.generate_synthetic --evaluate     # pick a method, score it once
    python -m scripts.generate_synthetic --method mixup # write the CSV

The generator only ever sees the real rows it is given. Every evaluation hands
it the TRAINING rows of that split and nothing else, so no holdout yield can
reach a synthetic row. That is the bug in the earlier 5000-row file: its
generator fitted district-crop distributions on all seasons, and the
"improvement" disappeared once the same amount of data was drawn from training
seasons only.

Methods (each keeps the NDVI -> yield link of real rows, which drawing yield
and features separately does not):
  jitter  a real row with small noise on the indices and on yield
  mixup   a blend of two real rows of the same district and crop, from
          different seasons -- a plausible in-between season

The method is chosen by leave-one-season-out INSIDE the training seasons. The
2021-22 / 2022-23 holdout is scored once, after the choice, and never used to
make it.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import r2_score

from app.crops import INDEX_FEATURES
import scripts.train_real as tr

FEATURE_NOISE = 0.02   # absolute, on indices whose seasonal std is ~0.1
YIELD_NOISE = 0.05     # log-scale, ~5%
METHODS = ("jitter", "mixup")


def generate(real: pd.DataFrame, method: str, n: int, seed: int = 0) -> pd.DataFrame:
    """n synthetic rows drawn from `real` only. Seasons are copied from the
    source row (mixup: the first parent), so season-based splits stay honest."""
    rng = np.random.default_rng(seed)
    real = real[real.actual_yield > 0].reset_index(drop=True)
    if method == "jitter":
        out = real.iloc[rng.integers(0, len(real), n)].copy()
        out[INDEX_FEATURES] += rng.normal(0, FEATURE_NOISE, (n, len(INDEX_FEATURES)))
        out["actual_yield"] *= np.exp(rng.normal(0, YIELD_NOISE, n))
    elif method == "mixup":
        groups = [g.index.to_numpy() for _, g in real.groupby(["district", "crop_type"]) if len(g) > 1]
        sizes = np.array([len(g) for g in groups], float)
        pick = rng.choice(len(groups), n, p=sizes / sizes.sum())
        a = np.array([rng.choice(groups[i], 2, replace=False) for i in pick])
        lam = rng.uniform(0, 1, (n, 1))
        cols = INDEX_FEATURES + ["actual_yield"]
        out = real.iloc[a[:, 0]].copy()
        out[cols] = lam * real.loc[a[:, 0], cols].to_numpy() + (1 - lam) * real.loc[a[:, 1], cols].to_numpy()
    else:
        raise ValueError(method)
    out["yield_confidence"] = f"Synthetic: {method} of training-season real rows"
    out["data_source"] = "synthetic"
    return out.reset_index(drop=True)


def _load(frame: pd.DataFrame, scratch: Path):
    """train_real.load on an in-memory frame, so features match production."""
    p = scratch / "_synthetic_eval.csv"
    frame.drop(columns="data_source").to_csv(p, index=False)
    tr.REAL_CSV = p
    X, y, d, s, c = tr.load()
    assert len(y) == len(frame), "train_real.load skipped rows; masks would misalign"
    return X, y, d, s, c


def score(real: pd.DataFrame, test_seasons, method, scratch, ratio=1.0):
    """(R2, anomaly R2) on REAL rows of test_seasons; synthetic built from the rest."""
    train_real = real[~real.season.isin(test_seasons)]
    parts = [real]
    if method:
        parts.append(generate(train_real, method, int(len(train_real) * ratio)))
    frame = pd.concat(parts, ignore_index=True)
    X, y, d, s, c = _load(frame, scratch)
    syn = np.arange(len(y)) >= len(real)
    test = np.isin(s, list(test_seasons))
    rf = RandomForestRegressor(**tr.RF_KWARGS).fit(X[~test], y[~test])
    te = test & ~syn
    pred = rf.predict(X[te])
    base, fb = tr.baselines(y[~syn], d[~syn], c[~syn], test[~syn])
    norm = np.array([base.get((a, b), fb.get(b)) for a, b in zip(d[te], c[te])])
    return r2_score(y[te], pred), r2_score(y[te] / norm, pred / norm)


def evaluate(real, scratch):
    holdout = sorted(tr.TEST_SEASONS)
    inner = sorted(set(real.season) - set(holdout))
    print(f"choosing on leave-one-season-out over training seasons {inner}\n")
    results = {}
    for m in (None,) + METHODS:
        r = np.array([score(real[~real.season.isin(holdout)], [s], m, scratch) for s in inner])
        results[m] = r.mean(0)
        print(f"  {m or 'real only':10s} R2 {r[:, 0].mean():.4f}  anomaly R2 {r[:, 1].mean():+.4f}")
    best = max(METHODS, key=lambda m: results[m][1])
    gain = results[best][1] - results[None][1]
    print(f"\nchosen: {best} (inner anomaly gain {gain:+.4f})")

    print(f"\nHOLDOUT {holdout}, scored once, real rows only")
    for m in (None, best):
        r2, an = score(real, holdout, m, scratch)
        print(f"  {m or 'real only':10s} R2 {r2:.4f}  anomaly R2 {an:+.4f}")
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--evaluate", action="store_true")
    ap.add_argument("--method", choices=METHODS, default="mixup")
    ap.add_argument("--ratio", type=float, default=1.0, help="synthetic rows per real training row")
    args = ap.parse_args()

    data = tr.DATA
    real = pd.read_csv(data / "training_data_real.csv")
    real["data_source"] = "real"
    if args.evaluate:
        evaluate(real, data / "research")
        (data / "research" / "_synthetic_eval.csv").unlink(missing_ok=True)
        return

    # The written file follows the production split: synthetic rows come from
    # training seasons only, so train_real's holdout stays clean if it is used.
    train_real = real[~real.season.isin(tr.TEST_SEASONS)]
    syn = generate(train_real, args.method, int(len(train_real) * args.ratio))
    out = data / "research" / f"{datetime.now():%Y%m%dT%H%M%S}_training_data_real_plus_{args.method}.csv"
    pd.concat([real, syn], ignore_index=True).to_csv(out, index=False)
    print(f"{len(real)} real + {len(syn)} synthetic -> {out}")


if __name__ == "__main__":
    sys.exit(main())
