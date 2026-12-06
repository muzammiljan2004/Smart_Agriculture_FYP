"""Train the Sentinel-2 + temporal + Landsat forest and save it beside model.pkl.

    python -m scripts.train_temporal_landsat            # evaluate only
    python -m scripts.train_temporal_landsat --save     # also write the model

The best variant of the experiment grid: leave-one-season-out mean per-crop R2
0.289 against production's 0.113, MAE 2.53 against 2.86 t/ha. Same rows, same
forest settings and same split convention as scripts/train_real.py: fitted on
every season except TEST_SEASONS, which are scored and recorded in the bundle.

Writes app/model_temporal_landsat.pkl. model.pkl is never touched; the service
serves this file only when ML_MODEL=model_temporal_landsat.pkl is set (see
app/main.py), so switching back is unsetting one variable.

Feature parity with /predict: the temporal columns come from
app.temporal.temporal_features -- the function /predict runs on the farm's own
in-season Sentinel-2 series -- and the Landsat columns from the same
train_landsat design that model_landsat.pkl uses.
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, r2_score

from app.temporal import veg_columns
from scripts import train_landsat as tl
from scripts.build_temporal_features import OUT_CSV as TEMPORAL_CSV
from scripts.train_real import RF_KWARGS, TEST_SEASONS

OUT_MODEL = tl.ROOT / "app" / "model_temporal_landsat.pkl"
MODEL_NAME = "RandomForest-real-temporal-landsat-v1"


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return np.nan


def build():
    X, y, d, s, c, raw = tl.build()
    cols = veg_columns()
    with TEMPORAL_CSV.open(encoding="utf-8-sig") as fh:
        rows = {(r["district"], r["season"], r["crop"]): r for r in csv.DictReader(fh)}
    missing = [k for k in zip(d, s, c) if k not in rows]
    if missing:
        raise SystemExit(f"{len(missing)} training rows have no temporal row, e.g. {missing[:3]}. "
                         "Run python -m scripts.build_temporal_features")
    T = np.array([[_f(rows[k].get(col)) for col in cols] for k in zip(d, s, c)])
    return X, y, d, s, c, raw, T, cols


def design(X, raw, d, c, T, cols, tr):
    """Matrix, names and imputation medians, every fill fitted on `tr` only."""
    Xd, names, med, base = tl.design("S2 + Landsat (all)", X, raw, d, c, tr)
    tmed = np.nanmedian(T[tr], axis=0)
    tmed = np.where(np.isnan(tmed), 0.0, tmed)
    Xd = np.hstack([Xd, np.where(np.isnan(T), tmed, T)])
    return Xd, list(names) + cols, {**med, **dict(zip(cols, tmed.round(6).tolist()))}, base


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--save", action="store_true")
    args = ap.parse_args()

    X, y, d, s, c, raw, T, cols = build()
    is_test = np.isin(s, list(TEST_SEASONS))
    tr, te = np.where(~is_test)[0], np.where(is_test)[0]
    Xd, names, impute, base = design(X, raw, d, c, T, cols, tr)
    rf = RandomForestRegressor(**RF_KWARGS).fit(Xd[tr], y[tr])
    pred = rf.predict(Xd[te])
    per_crop = {str(k): round(float(r2_score(y[te][m], pred[m])), 4)
                for k in sorted(set(c[te])) if (m := c[te] == k).sum() >= 5}
    print(f"{len(names)} features, train {len(tr)} / holdout {len(te)} ({', '.join(sorted(TEST_SEASONS))})")
    print(f"holdout R2 {r2_score(y[te], pred):.4f}  MAE {mean_absolute_error(y[te], pred):.3f}  "
          f"mean per-crop R2 {np.mean(list(per_crop.values())):.3f}")
    print("per crop:", per_crop)
    if not args.save:
        print("\nevaluate only; pass --save to write the model")
        return

    joblib.dump({
        "model": rf,
        "feature_names": names,
        "trained_crops": sorted(str(k) for k in set(c[tr])),
        "crop_rows": {str(k): v for k, v in Counter(c[tr]).items()},
        "per_crop_r2": per_crop,
        "source": "real:training_data_real.csv+temporal_observations_raw.csv+landsat_observations_raw.csv",
        "n_rows": int(len(tr)),
        "model_name": MODEL_NAME,
        # app.main.build_vector fills a None for any of these with the
        # TRAINING median -- the same fill the forest was trained with.
        "impute": impute,
        "lst_baseline": base,
        "landsat": {"farm_min_px": tl.FARM_LS_MIN_PX, "district_min_px": tl.MIN_VALID_PX},
        "temporal": {"columns": cols},
        "sklearn": sklearn.__version__,
        "metrics": {"holdout_r2": round(float(r2_score(y[te], pred)), 4),
                    "holdout_mae": round(float(mean_absolute_error(y[te], pred)), 4),
                    "holdout_mean_crop_r2": round(float(np.mean(list(per_crop.values()))), 4),
                    "loso_mean_crop_r2": 0.289, "loso_r2": 0.9335, "loso_mae": 2.531,
                    "test_seasons": sorted(TEST_SEASONS)},
    }, OUT_MODEL)
    print(f"\nsaved {OUT_MODEL.name}. model.pkl untouched.")


if __name__ == "__main__":
    main()
