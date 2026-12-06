"""Landsat scaling, QA masking, feature naming and train/inference parity.

    python -m tests.test_landsat

No pytest, no network, no database, no files written -- matching the other
tests here. Small synthetic arrays and rows only.
"""
import numpy as np
from fastapi import HTTPException

from app import landsat as ls
from app import landsat_features as lf
from app import main as m
from app.crops import CROPS, FEATURE_NAMES, INDEX_FEATURES
from scripts import train_landsat as tl
from scripts.train_real import SOIL_FEATURES, WEATHER_FEATURES, feature_names

checks = []


def check(fn):
    checks.append(fn)
    return fn


# ------------------------------------------------------------------ scaling

@check
def scaling_formulas():
    # USGS valid SR range 7273..43636 maps to ~0..1.
    assert abs(ls.scale_sr(7273) - 0.0000075) < 1e-9
    assert abs(ls.scale_sr(43636) - 1.0) < 1e-4
    assert ls.scale_sr(0) == -0.2, "fill DN 0 must scale to -0.2, then be masked"
    # A /10000 Sentinel-style rescale would give 0.8 here; C2 L2 gives 0.6.
    assert abs(ls.scale_sr(29091) - 0.6000025) < 1e-6
    sr = ls.scale_sr(np.array([10000, 20000]))
    assert np.allclose(sr, [0.075, 0.35])

    assert ls.scale_st_k(0) == 149.0
    k = ls.scale_st_k(43000)
    assert abs(k - (43000 * 0.00341802 + 149.0)) < 1e-9
    assert abs(ls.k_to_c(k) - (k - 273.15)) < 1e-12
    assert abs(float(ls.k_to_c(ls.scale_st_k(43000))) - 22.82486) < 1e-4


@check
def valid_ranges_mask_not_clamp():
    assert list(ls.sr_valid([-0.01, 0.0, 0.5, 1.0, 1.01])) == [False, True, True, True, False]
    assert list(ls.st_valid([149.0, 250.0, 300.0, 345.0, 350.0])) == [False, True, True, True, False]


# ---------------------------------------------------------------- QA masking

@check
def qa_bits():
    assert ls.QA_REJECT_MASK == 0b111111 == 63
    assert ls.QA_REJECT_BITS == {"fill": 0, "dilated_cloud": 1, "cirrus": 2,
                                 "cloud": 3, "cloud_shadow": 4, "snow": 5}
    # 21824 is the typical clear-land QA_PIXEL value for L8/L9 C2 (clear bit
    # 6 set, low-confidence bits 8/10/12/14 set): must be kept.
    assert ls.qa_clear(21824)
    # Bits 6 (clear) and 7 (water) and the confidence pairs do not reject.
    assert ls.qa_clear((1 << 6) | (1 << 7) | (0b01 << 8) | (0b01 << 14))
    for name, bit in ls.QA_REJECT_BITS.items():
        assert not ls.qa_clear(21824 | (1 << bit)), f"{name} (bit {bit}) must reject"
    qa = np.array([21824, 21824 | 8, 21824 | 16, 21824 | 2, 1])
    assert list(ls.qa_clear(qa)) == [True, False, False, False, False]


@check
def indices():
    out = ls.indices_np(blue=[0.04], green=[0.07], red=[0.05], nir=[0.40], swir1=[0.20])
    assert np.isclose(out["ndvi"][0], 0.35 / 0.45)
    assert np.isclose(out["ndmi"][0], 0.20 / 0.60)
    assert out["ndwi"][0] < 0, "McFeeters NDWI is negative over a crop"
    assert np.isclose(out["evi"][0], 2.5 * 0.35 / (0.40 + 0.30 - 0.30 + 1))
    # NDMI is the SAME formula as the Sentinel-2 `ndwi` (Gao): (NIR-SWIR1)/(NIR+SWIR1).
    nir, swir = 0.40, 0.20
    assert np.isclose(out["ndmi"][0], (nir - swir) / (nir + swir))


# ------------------------------------------------------------ feature naming

@check
def naming():
    assert len(set(lf.ALL)) == len(lf.ALL)
    assert lf.ALL == lf.REFLECTANCE + lf.THERMAL + lf.COMBINED
    assert all(n.startswith(("ls_", "s2_", "cmb_")) for n in lf.ALL), lf.ALL
    existing = (set(FEATURE_NAMES) | set(INDEX_FEATURES) | set(SOIL_FEATURES)
                | set(WEATHER_FEATURES) | {f"crop_{c}" for c in CROPS})
    assert not existing & set(lf.ALL), existing & set(lf.ALL)
    assert set(lf.NULLABLE) | lf.COUNTS == set(lf.ALL)


# --------------------------------------------------------- window features

def ls_row(d, ndvi, lst=20.0, px=50):
    return {"date": d, "ndvi": ndvi, "ndwi": -0.4, "ndmi": 0.2, "evi": 0.3,
            "lst_c": lst, "valid_px": px}


@check
def missing_is_explicit():
    f = lf.window_features([], [], "2024-12-01", "2025-03-15")
    assert set(f) == set(lf.ALL) - {"ls_lst_anom"}
    assert f["ls_n_obs"] == 0 and f["s2_n_obs"] == 0 and f["cmb_n_obs"] == 0
    assert f["ls_ndvi_mean"] is None and f["ls_lst_max"] is None and f["cmb_ls_frac"] is None
    assert f["cmb_max_gap_days"] == 104, "no observations = the whole window is a gap"


@check
def pre_sowing_and_window_are_refused():
    rows = [ls_row("2024-11-20", 0.9),      # before the window
            ls_row("2024-12-05", 0.1),      # in window, before sowing
            ls_row("2025-01-10", 0.6, lst=18.0),
            ls_row("2025-02-11", 0.8, lst=24.0),
            ls_row("2025-04-01", 0.2)]      # after the window
    f = lf.window_features(rows, [], "2024-12-01", "2025-03-15", sown="2024-12-20")
    assert f["ls_n_obs"] == 2, f
    assert f["ls_ndvi_mean"] == 0.7 and f["ls_ndvi_max"] == 0.8
    assert f["ls_lst_mean"] == 21.0 and f["ls_lst_max"] == 24.0
    # Without a sowing date (training), the window alone bounds it.
    assert lf.window_features(rows, [], "2024-12-01", "2025-03-15")["ls_n_obs"] == 3


@check
def min_pixels():
    rows = [ls_row("2025-01-10", 0.6, px=2), ls_row("2025-01-26", 0.7, px=40)]
    assert lf.window_features(rows, [], "2024-12-01", "2025-03-15", ls_min_px=3)["ls_n_obs"] == 1


@check
def merged_series_source_flag():
    s2 = [{"date": "2025-01-10", "ndvi": 0.6}, {"date": "2025-02-20", "ndvi": 0.8}]
    lsr = [ls_row("2025-01-11", 0.55),      # same canopy as S2 01-10: dropped
           ls_row("2025-01-30", 0.7)]       # fills a gap: kept, flagged LS
    merged = lf.merge_ndvi(s2, lsr)
    assert [(p["date"], p["source"]) for p in merged] == [
        ("2025-01-10", "S2"), ("2025-01-30", "LS"), ("2025-02-20", "S2")]
    f = lf.window_features(lsr, s2, "2024-12-01", "2025-03-15")
    assert f["cmb_n_obs"] == 3 and f["s2_n_obs"] == 2 and f["ls_n_obs"] == 2
    assert f["cmb_ls_frac"] == round(1 / 3, 4)
    assert f["cmb_ndvi_max"] == 0.8
    assert f["cmb_max_gap_days"] == 40        # 2024-12-01 -> 2025-01-10


@check
def lst_anomaly_baseline():
    base = lf.lst_baseline([("A", "wheat", 20.0), ("A", "wheat", 22.0),
                            ("B", "wheat", 30.0), ("A", "rice", None)])
    assert base["by_dc"] == {"A|wheat": 21.0, "B|wheat": 30.0}
    assert base["by_crop"] == {"wheat": round(72 / 3, 4)}
    assert lf.lst_anomaly(23.0, "A", "wheat", base) == 2.0
    assert lf.lst_anomaly(23.0, "Z", "wheat", base) == -1.0, "falls back to crop mean"
    assert lf.lst_anomaly(23.0, "A", "rice", base) is None, "no baseline at all"
    assert lf.lst_anomaly(None, "A", "wheat", base) is None
    assert list(lf.with_anomaly({k: None for k in lf.ALL if k != "ls_lst_anom"},
                                "A", "wheat", base)) == lf.ALL


# --------------------------------------------------- train/inference parity

def synthetic_training():
    """Four rows in the shape train_real.load() returns."""
    crops = np.array(["wheat", "wheat", "rice", "wheat"])
    districts = np.array(["A", "B", "A", "A"])
    base = list(feature_names(False, False))
    X = np.zeros((4, len(base)))
    X[:, :5] = 0.5
    for i, c in enumerate(crops):
        X[i, base.index(f"crop_{c}")] = 1
    raw = [lf.window_features([ls_row("2025-01-10", 0.6 + i / 10, lst=20 + i)], [],
                              "2024-12-01", "2025-03-15") for i in range(3)]
    raw.append(lf.window_features([], [], "2024-12-01", "2025-03-15"))   # no Landsat
    return X, raw, districts, crops


@check
def training_columns_are_inference_columns():
    X, raw, districts, crops = synthetic_training()
    tr = np.array([0, 1, 2])
    Xd, names, med, base = tl.design("S2 + Landsat (all)", X, raw, districts, crops, tr)
    assert names == list(feature_names(False, False)) + lf.ALL, names
    assert Xd.shape == (4, len(names))
    assert not np.isnan(Xd).any(), "every None must be imputed"
    # Medians fitted on TRAIN rows only: row 3 (no Landsat) gets them.
    assert med["ls_ndvi_mean"] == 0.7
    assert Xd[3, names.index("ls_ndvi_mean")] == 0.7
    assert Xd[3, names.index("ls_n_obs")] == 0, "counts are not imputed"
    # LST baseline from train rows only.
    assert base["by_dc"]["A|wheat"] == 20.0

    # Landsat-only keeps the crop one-hot but no S2 index.
    _, lo_names, *_ = tl.design("Landsat only", X, raw, districts, crops, tr)
    assert not set(INDEX_FEATURES) & set(lo_names)
    assert all(f"crop_{c}" in lo_names for c in CROPS)

    # Inference: the bundle declares exactly the training names; the vector
    # app.main builds from window_features() output fills every one of them.
    real = m._bundle
    try:
        m._bundle = {"trained_crops": ["wheat", "rice"], "feature_names": names,
                     "impute": med, "lst_baseline": base}
        live = lf.with_anomaly(lf.window_features(
            [ls_row("2025-01-26", 0.8, lst=23.0)], [{"date": "2025-01-10", "ndvi": 0.7}],
            "2024-12-01", "2025-03-15"), "A", "wheat", base)
        assert set(live) == set(lf.ALL)
        f = m.Features(crop_type="wheat", ndvi=0.5, evi=0.5, ndwi=0.5, savi=0.5, nbr=0.5)
        vec = m.build_vector(f, extra=live)
        assert len(vec) == len(names)
        assert vec[names.index("ls_ndvi_mean")] == 0.8
        assert vec[names.index("ls_lst_anom")] == 3.0
        assert vec[names.index("cmb_ls_frac")] == 0.5

        # No Landsat this cycle: present-but-None -> training median.
        empty = lf.with_anomaly(lf.window_features([], [], "2024-12-01", "2025-03-15"),
                                "A", "wheat", base)
        vec = m.build_vector(f, extra=empty)
        assert vec[names.index("ls_ndvi_mean")] == med["ls_ndvi_mean"]
        assert vec[names.index("ls_n_obs")] == 0

        # An ABSENT key is a lookup failure, not an observation: still refused.
        missing = dict(live)
        del missing["ls_lst_max"]
        try:
            m.build_vector(f, extra=missing)
            raise AssertionError("absent feature must refuse")
        except HTTPException as e:
            assert e.status_code == 503 and "ls_lst_max" in e.detail

        # The unseen-crop guard still fires first, whatever the schema.
        try:
            m.predict(m.Features(crop_type="maize", ndvi=0.5, evi=0.5, ndwi=0.5,
                                 savi=0.5, nbr=0.5), extra=live)
            raise AssertionError("unseen crop must be refused")
        except HTTPException as e:
            assert e.status_code == 422 and "maize" in e.detail
    finally:
        m._bundle = real


class _FakeQuery:
    """Just enough of the supabase query chain for landsat_extras."""

    def __init__(self, rows):
        self.rows = rows

    def table(self, _):
        return self

    def __getattr__(self, _):
        return lambda *a, **k: self

    def execute(self):
        return type("R", (), {"data": self.rows})()


@check
def inference_drops_pre_sowing_landsat():
    real_bundle, real_db, real_season = m._bundle, m.db, m.current_season
    # 2025-12-05 is inside the wheat window but BEFORE sowing; the fake DB
    # returns it anyway (it ignores .gte/.lte), so only the sowing rule can
    # keep it out. Its NDVI of 0.1 would drag the mean if it got through.
    rows = [ls_row("2025-12-05", 0.1), ls_row("2026-01-10", 0.6),
            ls_row("2026-02-11", 0.8), ls_row("2026-02-20", 0.9, px=1)]
    try:
        m._bundle = {"feature_names": lf.ALL, "landsat": {"farm_min_px": 3},
                     "lst_baseline": None}
        m.db = lambda: _FakeQuery(rows)
        m.current_season = lambda crop, today=None: "2025-26"   # window 2025-12-01..2026-03-15
        farm = {"id": "x", "crop_type": "wheat", "district": "A",
                "planting_date": "2025-12-20"}
        out = m.landsat_extras(farm, s2_rows=[])
        assert set(out) == set(lf.ALL)
        assert out["ls_n_obs"] == 2, out          # pre-sowing and 1-pixel dates dropped
        assert out["ls_ndvi_mean"] == 0.7 and out["ls_ndvi_max"] == 0.8, out
    finally:
        m._bundle, m.db, m.current_season = real_bundle, real_db, real_season


@check
def existing_bundle_unchanged():
    """A bundle with no Landsat names asks for nothing new."""
    real = m._bundle
    try:
        m._bundle = {"feature_names": list(INDEX_FEATURES) + [f"crop_{c}" for c in CROPS]}
        assert m.model_extras({"id": "x"}) == {}
    finally:
        m._bundle = real


if __name__ == "__main__":
    for fn in checks:
        fn()
        print(f"  OK  {fn.__name__}")
    print(f"\nlandsat self-check OK ({len(checks)} checks)")
