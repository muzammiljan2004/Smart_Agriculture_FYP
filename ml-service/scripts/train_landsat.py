"""Does Landsat 8/9 add anything? Sentinel-2 vs S2 + Landsat vs Landsat alone.

    python -m scripts.train_landsat                # full comparison, ~10 min
    python -m scripts.train_landsat --quick        # skip LOSO
    python -m scripts.train_landsat --save         # also write app/model_landsat.pkl

Never touches app/model.pkl, training_data_real.csv or the database. The
production trainer (scripts.train_real) is imported, not edited, so the
baseline it produces stays reproducible byte for byte.

SAME ROWS, SAME SPLIT, SAME FOREST. Rows come from train_real.load(), the
holdout is train_real.TEST_SEASONS (2021-22 + 2022-23), the forest is
train_real.RF_KWARGS (500 trees, depth 25, random_state 42), and the yield
norm for the anomaly target is train_real.baselines(). Every variant below
differs ONLY in its columns. Rows without a Landsat observation are kept, with
ls_n_obs = 0 and the values imputed, so no variant is scored on an easier
subset than another.

WHAT IS FITTED ON THE TRAINING SPLIT ONLY, in every fold:
  * the yield norm (anomaly target)          -- train_real.baselines
  * the LST baseline behind ls_lst_anom      -- landsat_features.lst_baseline
  * the imputation medians                   -- np.nanmedian over train rows

FOUR NUMBERS, as in train_real / evaluate_anomaly:
  holdout       pooled t/ha on the production split. Dominated by crop identity.
  anomaly       holdout R2 of yield / district-crop norm. The honest one: does
                this column set say whether THIS season is above normal?
  grouped       GroupKFold by district on training seasons (pooled t/ha).
  LOSO          each of the 8 seasons held out in turn (pooled and anomaly).

CONTROLS. A PLACEBO arm adds as many random columns as the full Landsat arm,
so "more columns" is priced separately from "Landsat columns".
"""
import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import RandomForestRegressor
from sklearn.inspection import permutation_importance
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import GroupKFold

from app import landsat_features as lf
from app.crops import INDEX_FEATURES, season_window
from scripts.build_temporal_features import MIN_VALID_PX
from scripts.train_real import (RF_KWARGS, TEST_SEASONS, baselines, feature_names,
                                load, to_anomaly)

ROOT = Path(__file__).resolve().parents[1]
S2_RAW = ROOT.parent / "experimental" / "temporal_features" / "temporal_observations_raw.csv"
LS_RAW = ROOT / "data" / "landsat_observations_raw.csv"
OUT_MODEL = ROOT / "app" / "model_landsat.pkl"
RESULTS = ROOT.parent / "experimental" / "landsat" / "results.json"
MODEL_NAME = "RandomForest-real-landsat-v1"

# Farm-scale minimum clear Landsat pixels per date at inference. A 1 ha
# circle is ~11 pixels at 30 m; 3 keeps a date whose field is mostly masked
# from counting as a full observation. Stored in the bundle, read by app.main.
FARM_LS_MIN_PX = 3

LS_COLS = ["ls_ndvi_mean", "ls_ndvi_max", "ls_ndwi_mean", "ls_ndmi_mean", "ls_evi_mean",
           "ls_lst_mean", "ls_lst_max", "ls_lst_anom", "ls_n_obs"]
N_PLACEBO = len(lf.ALL)

# label -> (keep S2 composite columns?, Landsat-derived columns, placebo?)
VARIANTS = {
    "S2 only (baseline)":       (True,  [],                       False),
    "S2 + Landsat (all)":       (True,  lf.ALL,                   False),
    "Landsat only":             (False, lf.REFLECTANCE + lf.THERMAL, False),
    "S2 + LST only":            (True,  lf.THERMAL,               False),
    "S2 + LS reflectance only": (True,  lf.REFLECTANCE,           False),
    "S2 + merged/coverage only": (True, lf.COMBINED,              False),
    "PLACEBO S2 + random cols": (True,  [],                       True),
}


def read_obs(path, crop_col):
    """{(crop, season, district): [row, ...]} with numeric fields parsed."""
    out = defaultdict(list)
    if not path.exists():
        return out
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            row = {"date": r["date"], "valid_px": int(float(r.get("valid_px") or 0))}
            for k in ("ndvi", "ndwi", "ndmi", "evi", "lst_c"):
                v = r.get(k)
                row[k] = float(v) if v not in (None, "") else None
            out[(r[crop_col], r["season"], r["district"])].append(row)
    return out


def build():
    """Base matrix from train_real.load() plus raw Landsat/merged features."""
    X, y, districts, seasons, crops = load()
    if not LS_RAW.exists():
        raise SystemExit(f"missing {LS_RAW}. Run: python -m scripts.fetch_landsat_observations")
    s2 = read_obs(S2_RAW, "crop")
    ls = read_obs(LS_RAW, "crop")

    raw = []
    for d, s, c in zip(districts, seasons, crops):
        start, end = season_window(c, s)
        raw.append(lf.window_features(ls.get((c, s, d), []), s2.get((c, s, d), []),
                                      start, end, ls_min_px=MIN_VALID_PX,
                                      s2_min_px=MIN_VALID_PX))
    return X, y, districts, seasons, crops, raw


def columns(raw, districts, crops, cols, train_idx):
    """[n x len(cols)] with ls_lst_anom and imputation fitted on train_idx only.

    Returns (matrix, medians, lst_baseline).
    """
    base = lf.lst_baseline((districts[i], crops[i], raw[i]["ls_lst_mean"]) for i in train_idx)
    full = [lf.with_anomaly(r, d, c, base) for r, d, c in zip(raw, districts, crops)]
    M = np.array([[np.nan if f[k] is None else float(f[k]) for k in cols] for f in full],
                 dtype=float).reshape(len(full), len(cols))
    med = np.nanmedian(M[train_idx], axis=0) if cols else np.array([])
    med = np.where(np.isnan(med), 0.0, med)
    M = np.where(np.isnan(M), med, M)
    return M, dict(zip(cols, med.round(6).tolist())), base


def design(variant, X, raw, districts, crops, train_idx):
    keep_s2, cols, placebo = VARIANTS[variant]
    n_idx = len(INDEX_FEATURES)
    # train_real.load() lays X out as feature_names(False, False): the five
    # S2 indices, then the crop one-hot. Landsat-only keeps the one-hot.
    parts = [X if keep_s2 else X[:, n_idx:]]
    names = list(feature_names(False, False))[0 if keep_s2 else n_idx:]
    med, base = {}, None
    if cols:
        M, med, base = columns(raw, districts, crops, cols, train_idx)
        parts.append(M)
        names += list(cols)
    if placebo:
        rng = np.random.default_rng(0)
        parts.append(rng.normal(size=(len(X), N_PLACEBO)))
        names += [f"placebo_{i}" for i in range(N_PLACEBO)]
    return np.hstack(parts), names, med, base


def fit_predict(Xd, y, districts, crops, tr, te, anomaly):
    """Fit on tr, predict te. Returns (pred_tha, true_tha, pred_anom, true_anom)."""
    mask = np.ones(len(y), bool)
    mask[tr] = False                                   # baselines() skips masked rows
    if anomaly:
        b, fb = baselines(y, districts, crops, mask)
        ya, scale = to_anomaly(y, districts, crops, b, fb)
        rf = RandomForestRegressor(**RF_KWARGS).fit(Xd[tr], ya[tr])
        pa = rf.predict(Xd[te])
        return pa * scale[te], y[te], pa, ya[te], rf
    rf = RandomForestRegressor(**RF_KWARGS).fit(Xd[tr], y[tr])
    p = rf.predict(Xd[te])
    return p, y[te], None, None, rf


def metrics(t, p):
    return {"r2": float(r2_score(t, p)), "rmse": float(np.sqrt(mean_squared_error(t, p))),
            "mae": float(mean_absolute_error(t, p))}


def evaluate(variant, X, y, districts, seasons, crops, raw, loso=True):
    is_test = np.isin(seasons, list(TEST_SEASONS))
    tr, te = np.where(~is_test)[0], np.where(is_test)[0]
    Xd, names, _, _ = design(variant, X, raw, districts, crops, tr)

    p, t, _, _, rf = fit_predict(Xd, y, districts, crops, tr, te, anomaly=False)
    out = {"n_features": len(names), "holdout": metrics(t, p)}

    _, _, pa, ta, rfa = fit_predict(Xd, y, districts, crops, tr, te, anomaly=True)
    out["anomaly"] = {"r2": float(r2_score(ta, pa)),
                      "r2_always_normal": float(r2_score(ta, np.ones_like(ta))),
                      "mae": float(mean_absolute_error(ta, pa))}

    # GroupKFold on training seasons. Design is rebuilt per fold so the LST
    # baseline and medians never see the fold's held-out districts.
    g = []
    for a, b in GroupKFold(5).split(tr, groups=districts[tr]):
        Xf, *_ = design(variant, X, raw, districts, crops, tr[a])
        pf, tf, *_ = fit_predict(Xf, y, districts, crops, tr[a], tr[b], anomaly=False)
        g.append(r2_score(tf, pf))
    out["grouped_r2"] = float(np.mean(g))

    if loso:
        pooled, anom = [], []
        for s in sorted(set(seasons)):
            te_s = np.where(seasons == s)[0]
            tr_s = np.where(seasons != s)[0]
            Xs, *_ = design(variant, X, raw, districts, crops, tr_s)
            ps, ts, *_ = fit_predict(Xs, y, districts, crops, tr_s, te_s, anomaly=False)
            _, _, pas, tas, _ = fit_predict(Xs, y, districts, crops, tr_s, te_s, anomaly=True)
            pooled.append(r2_score(ts, ps))
            anom.append(r2_score(tas, pas))
        out["loso"] = {"pooled_r2_mean": float(np.mean(pooled)),
                       "anomaly_r2_mean": float(np.mean(anom)),
                       "anomaly_r2_by_season": dict(zip(sorted(set(seasons)),
                                                        [round(float(v), 4) for v in anom]))}
    return out, (Xd, names, rf, rfa, tr, te)


def importances(Xd, names, rf, rfa, y, districts, crops, tr, te, top=15):
    """Impurity (train) and PERMUTATION (held-out) importance, pooled and anomaly."""
    mask = np.ones(len(y), bool)
    mask[tr] = False
    b, fb = baselines(y, districts, crops, mask)
    ya, _ = to_anomaly(y, districts, crops, b, fb)
    res = {}
    for label, model, target in (("pooled", rf, y), ("anomaly", rfa, ya)):
        pi = permutation_importance(model, Xd[te], target[te], n_repeats=10,
                                    random_state=42, scoring="r2", n_jobs=-1)
        perm = sorted(zip(names, pi.importances_mean, pi.importances_std),
                      key=lambda z: -z[1])
        imp = sorted(zip(names, model.feature_importances_), key=lambda z: -z[1])
        res[label] = {
            "permutation_heldout": [(n, round(float(m), 4), round(float(s), 4))
                                    for n, m, s in perm[:top]],
            "impurity_train": [(n, round(float(v), 4)) for n, v in imp[:top]],
        }
    return res


def coverage(raw, seasons):
    out = {}
    for s in sorted(set(seasons)):
        rows = [r for r, ss in zip(raw, seasons) if ss == s]
        out[s] = {
            "rows": len(rows),
            "with_landsat": round(sum(r["ls_n_obs"] > 0 for r in rows) / len(rows), 3),
            "mean_ls_obs": round(float(np.mean([r["ls_n_obs"] for r in rows])), 2),
            "mean_s2_obs": round(float(np.mean([r["s2_n_obs"] for r in rows])), 2),
            "mean_ls_frac_of_merged": round(float(np.nanmean(
                [r["cmb_ls_frac"] if r["cmb_ls_frac"] is not None else np.nan
                 for r in rows])), 3),
        }
    return out


def save(X, y, districts, seasons, crops, raw, results):
    variant = "S2 + Landsat (all)"
    is_test = np.isin(seasons, list(TEST_SEASONS))
    tr, te = np.where(~is_test)[0], np.where(is_test)[0]
    Xd, names, med, base = design(variant, X, raw, districts, crops, tr)
    rf = RandomForestRegressor(**RF_KWARGS).fit(Xd[tr], y[tr])
    pred = rf.predict(Xd[te])
    joblib.dump({
        "model": rf,
        "feature_names": names,
        "trained_crops": sorted(set(crops[tr])),
        "crop_rows": dict(Counter(crops[tr])),
        "per_crop_r2": {c: round(float(r2_score(y[te][m], pred[m])), 4)
                        for c in sorted(set(crops[te]))
                        if (m := crops[te] == c).sum() >= 5},
        "source": "real:training_data_real.csv+landsat_observations_raw.csv",
        "n_rows": int(len(tr)),
        "model_name": MODEL_NAME,
        # Read by app.main.build_vector: a None for one of these names is
        # replaced by the TRAINING median rather than refused.
        "impute": med,
        "lst_baseline": base,
        "landsat": {"farm_min_px": FARM_LS_MIN_PX, "district_min_px": MIN_VALID_PX,
                    "sklearn": sklearn.__version__},
        "metrics": {**{f"holdout_{k}": round(v, 4)
                       for k, v in results[variant]["holdout"].items()},
                    "anomaly_r2": round(results[variant]["anomaly"]["r2"], 4),
                    "grouped_r2_mean": round(results[variant]["grouped_r2"], 4),
                    "test_seasons": sorted(TEST_SEASONS)},
    }, OUT_MODEL)
    print(f"\nsaved {OUT_MODEL.name} ({len(names)} features). model.pkl untouched.")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quick", action="store_true", help="skip leave-one-season-out")
    ap.add_argument("--save", action="store_true", help=f"write {OUT_MODEL.name}")
    args = ap.parse_args()

    X, y, districts, seasons, crops, raw = build()
    print(f"rows {len(y)}  holdout {int(np.isin(seasons, list(TEST_SEASONS)).sum())}  "
          f"sklearn {sklearn.__version__}")
    cov = coverage(raw, seasons)
    print("\ncoverage by season (district rows):")
    for s, c in cov.items():
        print(f"  {s}  rows {c['rows']:4d}  with Landsat {c['with_landsat']:.0%}  "
              f"LS obs {c['mean_ls_obs']:5.2f}  S2 obs {c['mean_s2_obs']:5.2f}  "
              f"LS share of merged {c['mean_ls_frac_of_merged']:.2f}")

    results, keep = {}, None
    for v in VARIANTS:
        print(f"  evaluating {v} ...", flush=True)
        results[v], fitted = evaluate(v, X, y, districts, seasons, crops, raw,
                                      loso=not args.quick)
        if v == "S2 + Landsat (all)":
            keep = fitted

    head = (f"\n{'variant':27s} {'feat':>4s} {'hold R2':>8s} {'RMSE':>7s} {'MAE':>7s} "
            f"{'anom R2':>8s} {'grouped':>8s} {'LOSO':>7s} {'LOSO anom':>9s}")
    print(head)
    print("-" * len(head))
    for v, r in results.items():
        lo = r.get("loso", {})
        print(f"{v:27s} {r['n_features']:4d} {r['holdout']['r2']:8.4f} "
              f"{r['holdout']['rmse']:7.3f} {r['holdout']['mae']:7.3f} "
              f"{r['anomaly']['r2']:+8.4f} {r['grouped_r2']:8.4f} "
              f"{lo.get('pooled_r2_mean', float('nan')):7.4f} "
              f"{lo.get('anomaly_r2_mean', float('nan')):+9.4f}")
    print(f"anomaly 'always normal' R2 on the holdout: "
          f"{results['S2 only (baseline)']['anomaly']['r2_always_normal']:+.4f}")

    Xd, names, rf, rfa, tr, te = keep
    imp = importances(Xd, names, rf, rfa, y, districts, crops, tr, te)
    for label in ("pooled", "anomaly"):
        print(f"\nS2 + Landsat (all), {label} target -- permutation importance on HELD-OUT rows")
        for n, mval, s in imp[label]["permutation_heldout"]:
            print(f"  {n:20s} {mval:+.4f} +/- {s:.4f}")
        print(f"  impurity (train): "
              + ", ".join(f"{n} {v:.3f}" for n, v in imp[label]["impurity_train"][:8]))

    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps({"coverage": cov, "variants": results,
                                   "importance_s2_plus_landsat": imp,
                                   "test_seasons": sorted(TEST_SEASONS),
                                   "rf_kwargs": {k: v for k, v in RF_KWARGS.items()
                                                 if k != "n_jobs"}},
                                  indent=2), encoding="utf-8")
    print(f"\nwrote {RESULTS}")

    if args.save:
        save(X, y, districts, seasons, crops, raw, results)


if __name__ == "__main__":
    main()
