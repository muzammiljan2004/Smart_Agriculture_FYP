"""Serving parity for model_temporal_landsat.pkl.

    python -m tests.test_temporal_landsat

The one property that matters for a wider model: /predict must hand the
forest the same numbers, in the same order, that it was trained on. These
checks take real TRAINING rows, push their raw observations through the
serving path (temporal_extras -> build_vector -> predict) and require the
served prediction to equal the forest's own prediction on the training
matrix. Offline: the database and Earth Engine are never called.
"""
import csv
from datetime import date

import joblib
import numpy as np

from app import main as m
from app.temporal import veg_columns
from scripts import build_temporal_features as btf
from scripts import train_temporal_landsat as ttl

checks = []


def check(fn):
    checks.append(fn)
    return fn


BUNDLE = joblib.load(ttl.OUT_MODEL)
X, Y, D, S, C, RAW, T, COLS = ttl.build()
OBS = btf.load_raw()
SAMPLE = [0, 400, 900, 1300, 1800, 2300]          # rows across crops and seasons


def _as_s2_rows(obs):
    """District observations shaped like satellite_features rows."""
    return [{"date": o["date"].isoformat(), "valid_px": o["valid_px"],
             **{k: o[k] for k in m.INDEX_FEATURES}} for o in obs]


@check
def temporal_extras_equals_training_rows():
    with ttl.TEMPORAL_CSV.open(encoding="utf-8-sig") as fh:
        csv_rows = {(r["district"], r["season"], r["crop"]): r for r in csv.DictReader(fh)}
    real_season = m.current_season
    try:
        for i in SAMPLE:
            key = (D[i], S[i], C[i])
            m.current_season = lambda crop, today=None, s=S[i]: s
            got = m.temporal_extras({"crop_type": C[i]}, _as_s2_rows(OBS.get((C[i], S[i], D[i]), [])),
                                    set(veg_columns()))
            for col in veg_columns():
                want = csv_rows[key][col]
                have = got[col]
                assert (want == "" and have is None) or abs(float(want) - have) < 1e-9, (key, col, want, have)
    finally:
        m.current_season = real_season


@check
def served_prediction_equals_training_matrix():
    is_test = np.isin(S, list(ttl.TEST_SEASONS))
    Xd, names, impute, _ = ttl.design(X, RAW, D, C, T, COLS, np.where(~is_test)[0])
    assert names == BUNDLE["feature_names"], "feature order drifted from the saved bundle"
    real_bundle, real_season = m._bundle, m.current_season
    try:
        m._bundle = BUNDLE
        for i in SAMPLE:
            m.current_season = lambda crop, today=None, s=S[i]: s
            extra = {**{n: v for n, v in zip(names, Xd[i]) if n in RAW[i] or n.startswith(("ls_", "s2_", "cmb_"))},
                     **m.temporal_extras({"crop_type": C[i]}, _as_s2_rows(OBS.get((C[i], S[i], D[i]), [])),
                                         set(BUNDLE["temporal"]["columns"]))}
            f = m.Features(**{k: float(X[i][j]) for j, k in enumerate(m.INDEX_FEATURES)}, crop_type=C[i])
            served = m.predict(f, extra).predicted_yield
            direct = round(float(BUNDLE["model"].predict(Xd[i:i + 1])[0]), 2)
            assert abs(served - direct) < 0.011, (D[i], S[i], C[i], served, direct)
    finally:
        m._bundle, m.current_season = real_bundle, real_season


@check
def early_season_gaps_are_imputed_not_refused():
    # Two observations only: most segment columns are None. They must be
    # filled with the training medians the bundle carries, never refused.
    real_bundle, real_season = m._bundle, m.current_season
    try:
        m._bundle = BUNDLE
        m.current_season = lambda crop, today=None: "2024-25"
        rows = [{"date": "2024-12-05", "valid_px": 40, "ndvi": .3, "evi": .2, "ndwi": .05, "savi": .2, "nbr": .1},
                {"date": "2024-12-20", "valid_px": 40, "ndvi": .35, "evi": .22, "ndwi": .06, "savi": .22, "nbr": .12}]
        extra = m.temporal_extras({"crop_type": "wheat"}, rows, set(BUNDLE["temporal"]["columns"]))
        assert any(v is None for v in extra.values()), "expected unfilled segments this early"
        assert all(c in BUNDLE["impute"] for c in BUNDLE["temporal"]["columns"])
        extra.update({n: None for n in BUNDLE["feature_names"] if n.startswith(("ls_", "s2_", "cmb_"))})
        p = m.predict(m.Features(ndvi=.33, evi=.21, ndwi=.05, savi=.21, nbr=.11, crop_type="wheat"), extra)
        assert 0.5 < p.predicted_yield < 8, p
    finally:
        m._bundle, m.current_season = real_bundle, real_season


@check
def temporal_landsat_is_the_default():
    assert m.PRODUCTION_MODEL == "model_temporal_landsat.pkl"
    assert m.MODEL_PATH.name == m.PRODUCTION_MODEL or __import__("os").environ.get("ML_MODEL")


if __name__ == "__main__":
    for fn in checks:
        fn()
        print(f"  OK  {fn.__name__}")
    print(f"\ntemporal+landsat serving self-check OK ({len(checks)} checks)")
