"""Index formulas, Landsat scaling and QA masking, splits, seeds, model file
and train/serve parity. Offline: Earth Engine images are replaced by a tiny
numpy-backed stand-in, so the REAL expression graph in app.field is evaluated.
"""
import math
import warnings
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app import field, fieldmask, landsat as ls, main, research
from app.crops import CROPS, FEATURE_NAMES, INDEX_FEATURES

APP = Path(__file__).resolve().parents[1] / "app"


# --------------------------------------------------------------- Sentinel-2 formulas
class Img:
    """The ee.Image methods _mask_and_index uses, over scalar numpy values."""

    def __init__(self, bands):
        self.b = {k: np.float64(v) for k, v in bands.items()}

    def _one(self):
        return next(iter(self.b.values()))

    def select(self, name):
        return Img({name: self.b[name]})

    def _op(self, other, fn):
        o = other._one() if isinstance(other, Img) else np.float64(other)
        return Img({k: fn(v, o) for k, v in self.b.items()})

    def divide(self, o):
        return self._op(o, lambda a, b: a / b)

    def subtract(self, o):
        return self._op(o, lambda a, b: a - b)

    def add(self, o):
        return self._op(o, lambda a, b: a + b)

    def multiply(self, o):
        return self._op(o, lambda a, b: a * b)

    def rename(self, names):
        return Img(dict(zip(names, self.b.values())))

    def copyProperties(self, *_a, **_k):
        return self


def _s2(monkeypatch, **dn):
    from app import gee

    monkeypatch.setattr(gee, "_mask_clouds", lambda img: img)
    monkeypatch.setattr(field, "ee", SimpleNamespace(Image=SimpleNamespace(
        cat=lambda imgs: Img({str(i): x._one() for i, x in enumerate(imgs)}))))
    return field._mask_and_index(Img(dn)).b


def test_sentinel2_indices_match_hand_calculation(monkeypatch):
    # DN: blue 500, red 800, NIR 3000, SWIR1 1800, SWIR2 1000 (scale 1/10000)
    out = _s2(monkeypatch, B2=500, B4=800, B8=3000, B11=1800, B12=1000)
    b2, b4, b8, b11, b12 = .05, .08, .30, .18, .10
    want = {
        "ndvi": (b8 - b4) / (b8 + b4),                            # 0.578947
        "evi": 2.5 * (b8 - b4) / (b8 + 6 * b4 - 7.5 * b2 + 1),    # 0.390071
        "ndwi": (b8 - b11) / (b8 + b11),                          # 0.25 (Gao)
        "savi": 1.5 * (b8 - b4) / (b8 + b4 + 0.5),                # 0.375
        "nbr": (b8 - b12) / (b8 + b12),                           # 0.5
    }
    for k, v in want.items():
        assert math.isclose(out[k], v, rel_tol=1e-9), (k, out[k], v)
    assert math.isclose(out["ndvi"], 0.578947, abs_tol=1e-6)
    assert math.isclose(out["savi"], 0.375, abs_tol=1e-9)


def test_landsat_indices_match_hand_calculation():
    i = ls.indices_np(0.05, 0.07, 0.08, 0.30, 0.18)
    assert math.isclose(float(i["ndvi"]), 0.22 / 0.38)
    assert math.isclose(float(i["ndwi"]), -0.23 / 0.37)
    assert math.isclose(float(i["ndmi"]), 0.12 / 0.48)


# --------------------------------------------------------------- Landsat scaling
def test_landsat_sr_scaling():
    # 10000 * 2.75e-5 - 0.2 = 0.075
    assert math.isclose(float(ls.scale_sr(10000)), 0.075, abs_tol=1e-12)


def test_landsat_st_scaling():
    # 44000 * 0.00341802 + 149.0 = 299.39288 K. (The test plan's "about 299.2"
    # is off by 0.19 K; the USGS C2 L2 factors give 299.39.)
    assert math.isclose(float(ls.scale_st_k(44000)), 299.39288, abs_tol=1e-4)
    assert math.isclose(float(ls.k_to_c(ls.scale_st_k(44000))), 26.24288, abs_tol=1e-4)


@pytest.mark.parametrize("name,bit", [("dilated_cloud", 1), ("cirrus", 2), ("cloud", 3),
                                      ("cloud_shadow", 4), ("snow", 5), ("fill", 0)])
def test_qa_bit_rejects(name, bit):
    assert ls.QA_REJECT_BITS[name] == bit
    assert not bool(ls.qa_clear(1 << bit))
    assert not bool(ls.qa_clear((1 << bit) | (1 << 6)))     # even with "clear" also set


def test_qa_clear_pixel_is_kept():
    assert bool(ls.qa_clear(1 << 6))                # bit 6 = clear
    assert bool(ls.qa_clear(21824))                 # typical clear land value (bits 6,8,10,12,14)


def test_fully_masked_window_has_no_value_and_count_zero():
    s = fieldmask.robust_stats([np.nan, np.nan, np.nan])
    assert s["count"] == 0 and s["mean"] is None   # stored as SQL null, never 0


# --------------------------------------------------------------- splits and seeds
def _meta(seasons, synthetic=None):
    s = np.array(seasons)
    return {"season": s, "synthetic": np.zeros(len(s), bool) if synthetic is None
            else np.array(synthetic)}


def test_season_holdout_has_no_season_overlap():
    seasons = ["2018-19", "2019-20", "2021-22", "2022-23", "2023-24"] * 4
    (tr, te), = research._folds("season_holdout", len(seasons), _meta(seasons), .8)[0]
    s = np.array(seasons)
    assert not set(s[tr]) & set(s[te])
    assert set(s[te]) == set(research.HOLDOUT_SEASONS)


def test_holdout_seasons_match_production_trainer():
    from scripts.train_real import TEST_SEASONS

    assert set(research.HOLDOUT_SEASONS) == set(TEST_SEASONS)


def test_random_split_is_seeded():
    a = research._random_idx(100, .8)
    b = research._random_idx(100, .8)
    assert all((x == y).all() for x, y in zip(a, b))
    c = research._random_idx(100, .8, seed=7)
    assert not (a[0] == c[0]).all()


def test_metrics_reproducible_with_same_seed():
    from sklearn.ensemble import RandomForestRegressor

    rng = np.random.default_rng(1)
    X, y = rng.random((80, 6)), rng.random(80)
    preds = [RandomForestRegressor(n_estimators=10, random_state=42).fit(X, y).predict(X)
             for _ in range(2)]
    assert (preds[0] == preds[1]).all()
    m1 = research._regression_metrics(y, preds[0])
    m2 = research._regression_metrics(y, preds[1])
    assert m1 == m2


# --------------------------------------------------------------- model file
def test_sklearn_matches_requirements_pin():
    import sklearn

    req = (APP.parent / "requirements.txt").read_text(encoding="utf-8")
    pin = next(l.split("==")[1].strip() for l in req.splitlines()
               if l.startswith("scikit-learn=="))
    assert sklearn.__version__ == pin


@pytest.mark.skipif(not (APP / "model.pkl").exists(),
                    reason="app/model.pkl is gitignored; build it with python -m scripts.train_real")
def test_model_pkl_loads_cleanly_under_pinned_sklearn():
    import joblib
    from sklearn.exceptions import InconsistentVersionWarning

    with warnings.catch_warnings():
        warnings.simplefilter("error", InconsistentVersionWarning)
        b = joblib.load(APP / "model.pkl")
    assert b["model"].n_features_in_ == len(b["feature_names"])
    assert set(b["trained_crops"]) <= set(CROPS)


@pytest.mark.skipif(not (APP / "model.pkl").exists(), reason="app/model.pkl not present")
def test_served_vector_matches_model_pkl_schema(monkeypatch):
    import joblib

    b = joblib.load(APP / "model.pkl")
    monkeypatch.setattr(main, "_bundle", b)
    f = main.Features(ndvi=.6, evi=.4, ndwi=.2, savi=.4, nbr=.3, crop_type="wheat")
    extra = {n: 1.0 for n in b["feature_names"]
             if n not in INDEX_FEATURES and not n.startswith("crop_")}
    vec = main.build_vector(f, extra)
    assert len(vec) == len(b["feature_names"])
    for i, n in enumerate(b["feature_names"]):
        if n in INDEX_FEATURES:
            assert vec[i] == getattr(f, n), n
        elif n == "crop_wheat":
            assert vec[i] == 1


def test_base_feature_names_are_training_feature_names():
    from scripts.train_real import feature_names

    assert feature_names(False, False) == FEATURE_NAMES
