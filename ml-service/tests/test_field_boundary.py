"""Field boundaries and crop-pixel masking, offline.

    python -m tests.test_field_boundary

No pytest, no network, no database, no files written. Synthetic polygons and
small numpy grids exercise app.boundary and the numpy reference half of
app.fieldmask; stubs stand in for the database where app.main is touched.
"""
import math
import re
from pathlib import Path

import numpy as np
from fastapi import HTTPException

from app import boundary as b
from app import fieldmask as fm
from app import main as m
from app import report
from app.crops import INDEX_FEATURES
from scripts import build_masked_training_dataset as bm

ROOT = Path(__file__).resolve().parents[2]
checks = []


def check(fn):
    checks.append(fn)
    return fn


def square(x0=73.90, y0=31.80, d=0.002):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x0 + d, y0], [x0 + d, y0 + d],
                                                [x0, y0 + d], [x0, y0]]]}


def refuses(geojson, *words):
    try:
        b.validate(geojson)
    except b.BoundaryInvalid as e:
        assert all(w.lower() in str(e).lower() for w in words), str(e)
        return
    raise AssertionError(f"should have refused: {geojson}")


# ------------------------------------------------------------ validation

@check
def valid_polygon():
    v = b.validate(square())
    assert v["n_vertices"] == 4
    assert 3.5 < v["area_ha"] < 4.5, v["area_ha"]     # ~190 m x 222 m


@check
def self_intersecting():
    x, y, d = 73.9, 31.8, 0.002
    bowtie = {"type": "Polygon", "coordinates": [[[x, y], [x + d, y + d], [x + d, y],
                                                  [x, y + d], [x, y]]]}
    refuses(bowtie, "crosses itself")


@check
def too_small_and_too_big():
    refuses(square(d=0.0001), "minimum")          # ~0.01 ha
    refuses(square(d=0.03), "maximum")            # ~950 ha


@check
def outside_punjab():
    refuses(square(x0=67.0, y0=25.0), "outside Punjab")


@check
def open_ring():
    g = square()
    g["coordinates"][0] = g["coordinates"][0][:-1]
    refuses(g, "not closed")


@check
def lat_lon_swapped():
    g = square()
    g["coordinates"][0] = [[y, x] for x, y in g["coordinates"][0]]
    refuses(g, "swapped")


@check
def shape_rules():
    refuses({"type": "MultiPolygon", "coordinates": []}, "single polygon")
    refuses({"type": "Point", "coordinates": [73.9, 31.8]}, "Polygon")
    g = square()
    g["coordinates"].append(g["coordinates"][0])
    refuses(g, "no holes")
    tri = {"type": "Polygon", "coordinates": [[[73.9, 31.8], [73.902, 31.8], [73.9, 31.8]]]}
    refuses(tri, "at least 3")
    n = b.MAX_VERTICES + 5
    ring = [[73.9 + 0.003 * math.cos(2 * math.pi * i / n), 31.8 + 0.003 * math.sin(2 * math.pi * i / n)]
            for i in range(n)]
    refuses({"type": "Polygon", "coordinates": [ring + [ring[0]]]}, "limit")
    # A Feature wrapping a Polygon is accepted; a double-tapped corner is not a corner.
    g = square()
    g["coordinates"][0].insert(1, g["coordinates"][0][1])
    assert b.validate({"type": "Feature", "geometry": g})["n_vertices"] == 4


@check
def area_against_known_rectangle():
    # On a sphere a lat/lng rectangle has the exact area R^2 * dlng * (sin y1 - sin y0).
    x0, y0, dx, dy = 73.9, 31.8, 0.01, 0.008
    g = {"type": "Polygon", "coordinates": [[[x0, y0], [x0 + dx, y0], [x0 + dx, y0 + dy],
                                             [x0, y0 + dy], [x0, y0]]]}
    exact = (b.EARTH_R ** 2 * math.radians(dx)
             * (math.sin(math.radians(y0 + dy)) - math.sin(math.radians(y0))) / 10_000)
    got = b.geodesic_area_ha(g["coordinates"][0])
    assert abs(got - exact) / exact < 1e-9, (got, exact)
    # And the plain metres-per-degree estimate agrees to well under 0.5%.
    w = math.radians(dx) * b.EARTH_R * math.cos(math.radians(y0 + dy / 2))
    h = math.radians(dy) * b.EARTH_R
    assert abs(got - w * h / 10_000) / got < 0.005
    # Orientation does not matter.
    rev = list(reversed(g["coordinates"][0]))
    assert abs(b.geodesic_area_ha(rev) - got) < 1e-9


@check
def centroid_of_rectangle():
    v = b.validate(square(73.9, 31.8, 0.002))
    assert abs(v["lat"] - 31.801) < 1e-9 and abs(v["lng"] - 73.901) < 1e-9
    # L-shape: centroid is pulled toward the larger arm, and lat comes first.
    L = {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 1], [1, 1], [1, 3], [0, 3], [0, 0]]]}
    lat, lng = b.centroid(L["coordinates"][0])
    assert abs(lng - 0.75) < 1e-9 and abs(lat - 1.25) < 1e-9, (lat, lng)


# ---------------------------------------------------------- point fallback

@check
def point_farm_falls_back():
    farm = {"id": "x", "gps_lat": 31.8, "gps_lng": 73.9, "polygon_geojson": None}
    assert m.farm_boundary(farm) is None
    assert m.farm_marker(farm) == fm.POINT_MARKER == "point"
    poly = {**farm, "polygon_geojson": square()}
    assert m.farm_boundary(poly)["type"] == "Polygon"
    assert m.farm_marker(poly) == fm.POLYGON_MARKER == "polygon:" + fm.MASKING_VERSION
    # A stored polygon that no longer validates is refused before any EE work.
    try:
        m.farm_boundary({**farm, "polygon_geojson": square(d=0.0001)})
        raise AssertionError("tiny stored polygon must be refused")
    except HTTPException as e:
        assert e.status_code == 422 and "Redraw" in e.detail


# ------------------------------------------------------------- masking

def grid(n=20):
    inside = np.ones((n, n), bool)
    label = np.full((n, n), fm.DW_CLASSES["crops"])
    # three dates: bare after sowing, then green, then green
    stack = np.stack([np.full((n, n), 0.12), np.full((n, n), 0.55), np.full((n, n), 0.80)])
    return inside, label, stack


@check
def road_strip_removed():
    inside, label, stack = grid()
    label[:, 9:11] = fm.DW_CLASSES["built"]          # a 20 m road through the field
    stack[:, :, 9:11] = 0.15
    mask, meta = fm.static_mask(inside, stack, label=label)
    assert not mask[:, 9:11].any(), "road pixels must be excluded"
    assert mask[5:15, 3].all() and mask[5:15, 15].all(), "crop either side is kept"
    assert meta["landcover_source"] == "dynamicworld"


@check
def bare_then_green_is_kept():
    inside, label, stack = grid()
    label[:] = fm.DW_CLASSES["bare"]                  # DW calls the season's mode "bare"
    mask, _ = fm.static_mask(inside, stack, label=label)
    assert mask[3:-3, 3:-3].all(), "bare soil before green-up is the same field"


@check
def never_green_strip_removed():
    inside, label, stack = grid()
    stack[:, :, :4] = 0.2                             # a path labelled crops that never greens
    mask, _ = fm.static_mask(inside, stack, label=label)
    assert not mask[:, :4].any()
    # Clouds (NaN) on some dates do not decide persistence; the clear peak does.
    inside, label, stack = grid()
    stack[1:, 5:8, 5:8] = np.nan
    stack[0, 5:8, 5:8] = 0.62
    assert fm.static_mask(inside, stack, label=label)[0][5:8, 5:8].all()


@check
def landcover_classes():
    lab = np.array([fm.DW_CLASSES[c] for c in fm.DW_CLASSES])
    keep = fm.landcover_keep(lab)
    kept = {c for c, k in zip(fm.DW_CLASSES, keep) if k}
    assert kept == set(fm.DW_KEEP) == {"crops", "bare", "grass", "flooded_vegetation"}
    for gone in ("built", "water", "trees", "snow_and_ice", "shrub_and_scrub"):
        assert gone not in kept
    # WorldCover fallback keeps class 40 only.
    assert list(fm.landcover_keep(None, worldcover=[10, 40, 50, 60, 80])) == [False, True, False, False, False]
    inside, _, stack = grid(12)
    _, meta = fm.static_mask(inside, stack, label=None, worldcover=np.full((12, 12), 40))
    assert meta["landcover_source"] == "worldcover"


@check
def mad_outliers():
    v = [0.70, 0.71, 0.72, 0.69, 0.70, 0.71, 0.10, 0.12]     # two shed pixels
    s = fm.robust_stats(v + [np.nan])                        # a cloud is not a pixel
    assert s["count"] == 8
    assert abs(s["px_ndvi_tmean"] - np.mean(v[:6])) < 1e-4
    assert s["px_outlier_frac"] == 0.25
    assert abs(s["mean"] - round(float(np.mean(v)), 4)) < 1e-9, "mean keeps every masked pixel"
    assert s["px_ndvi_median"] == 0.70
    # MAD == 0 rejects nothing.
    z = fm.robust_stats([0.5] * 5 + [0.9, 0.1])
    assert z["px_outlier_frac"] == 0.0
    assert fm.robust_stats([np.nan, np.nan])["count"] == 0


@check
def edge_shrink_and_fallback():
    inside, label, stack = grid(20)
    mask, meta = fm.static_mask(inside, stack, label=label)
    assert not meta["edge_fallback"]
    assert not mask[0].any() and not mask[:, -1].any(), "one-pixel edge dropped (10 m at 10 m)"
    assert meta["valid_px_static"] == 18 * 18
    # A thin 3 x 6 strip: shrinking leaves 4 pixels < MIN_VALID_PX, so the
    # unshrunk polygon is used and flagged.
    thin = np.zeros((10, 10), bool)
    thin[3:6, 2:8] = True
    lab = np.full((10, 10), fm.DW_CLASSES["crops"])
    st = np.full((2, 10, 10), 0.8)
    mask, meta = fm.static_mask(thin, st, label=lab)
    assert meta["edge_fallback"] and meta["valid_px_static"] == 18
    assert (mask == thin).all()
    # Landsat shrinks 30 m on a 30 m grid: one pixel, same rule.
    assert math.ceil(fm.EDGE_M["LANDSAT"] / fm.SCALE_M["LANDSAT"]) == 1


@check
def valid_pixel_fraction_math():
    inside, label, stack = grid(10)
    label[:, :5] = fm.DW_CLASSES["water"]
    mask, meta = fm.static_mask(inside, stack, label=label)
    n = int(mask.sum())
    assert meta["drawn_px"] == 100
    assert meta["valid_pixel_fraction"] == round(n / 100, 4)
    assert meta["effective_area_ha"] == round(n * 100 / 10_000, 4)   # 10 m pixels


@check
def caveats_and_confidence():
    notes, low = fm.caveats({"valid_pixel_fraction": 0.3, "valid_px": 40}, drawn_area_ha=2.0)
    assert low and any("30%" in n for n in notes)
    notes, low = fm.caveats({"valid_pixel_fraction": 0.9, "valid_px": 5})
    assert low and any("5 usable" in n for n in notes)
    notes, low = fm.caveats({"valid_pixel_fraction": 0.9, "valid_px": 400}, drawn_area_ha=0.2)
    assert not low and any("small" in n for n in notes)
    assert fm.caveats({"valid_pixel_fraction": 0.9, "valid_px": 400}, drawn_area_ha=4.0) == ([], False)


@check
def prediction_area_and_confidence():
    pred = m.Prediction(predicted_yield=4.0, confidence_interval=[3.8, 4.2],
                        model_used="t", crop_type="wheat", model_status="validated")
    row = {"feature_geometry": fm.POLYGON_MARKER, "valid_pixel_fraction": 0.4,
           "valid_px": 300, "effective_area_ha": 3.0}
    m.apply_mask_quality(pred, row, {"area_ha": 5.0, "area_hectares": 5.0})
    assert pred.model_status == "preliminary"
    lo, hi = pred.confidence_interval
    assert abs((hi - lo) - 0.4 * fm.LOW_CONFIDENCE_WIDEN) < 1e-6, pred.confidence_interval
    assert pred.area == {"drawn_ha": 5.0, "effective_ha": 3.0, "basis": "effective",
                         "basis_ha": 3.0, "total_yield_t": 12.0}, pred.area
    assert any("40%" in c for c in pred.caveats)

    # Point farm: unchanged confidence, declared area, no mask fields.
    pt = m.Prediction(predicted_yield=4.0, confidence_interval=[3.8, 4.2],
                      model_used="t", crop_type="wheat")
    m.apply_mask_quality(pt, {"feature_geometry": "point"}, {"area_hectares": 2.0})
    assert pt.confidence_interval == [3.8, 4.2] and pt.valid_pixel_fraction is None
    assert pt.area["basis"] == "declared" and pt.area["total_yield_t"] == 8.0
    m.apply_mask_quality(pt, {"feature_geometry": "point"}, {"area_hectares": None})
    assert pt.area["total_yield_t"] is None

    pdf = report.build({"farmer_name": "T", "gps_lat": 31.8, "gps_lng": 73.9},
                       pred.model_dump())
    assert pdf[:4] == b"%PDF"


# ------------------------------------------------- train / serve parity

class _Capture:
    def __init__(self):
        self.calls = []

    def table(self, name):
        self.name = name
        return self

    def __getattr__(self, op):
        def f(*a, **k):
            self.calls.append((self.name, op, a))
            return self
        return f

    def execute(self):
        return type("R", (), {"data": []})()


@check
def train_inference_column_parity():
    # The training CSV and the stored inference row carry the same feature and
    # provenance columns, from the same constants.
    for col in (*INDEX_FEATURES, *fm.PX_FEATURES, *fm.META_COLUMNS, "valid_px"):
        assert col in bm.FIELDNAMES, col
    row = {"date": "2025-01-10", **{k: 0.5 for k in INDEX_FEATURES}, "valid_px": 100,
           "px_ndvi_median": 0.5, "px_ndvi_tmean": 0.51, "px_outlier_frac": 0.02,
           "feature_geometry": fm.POLYGON_MARKER, "masking_version": fm.MASKING_VERSION,
           "valid_pixel_fraction": 0.8, "effective_area_ha": 3.2, "sources": ["S2"]}
    cap, real = _Capture(), m.db
    try:
        m.db = lambda: cap
        m._store_series("farm", [row], fm.POLYGON_MARKER)
    finally:
        m.db = real
    upsert = next(c for c in cap.calls if c[1] == "upsert")
    stored = upsert[2][0][0]
    for col in (*INDEX_FEATURES, *fm.PX_FEATURES, *fm.META_COLUMNS, "valid_px"):
        assert col in stored, col
    assert stored["feature_geometry"] == "polygon:" + stored["masking_version"]
    # Rows of any other geometry are cleared first, so two pixel sets never mix.
    assert ("satellite_features", "neq", ("feature_geometry", fm.POLYGON_MARKER)) in cap.calls
    # The EE row builder emits exactly the px_ columns.
    out = fm._row({"ndvi_mean": 0.5, "ndvi_count": 3, "px_ndvi_median": 0.5,
                   "px_ndvi_tmean": 0.5, "px_outlier_frac": 0.0}, INDEX_FEATURES)
    assert set(fm.PX_FEATURES) <= set(out)

    # A point farm still stores a point row, with no masking columns filled.
    cap = _Capture()
    try:
        m.db = lambda: cap
        m._store_series("farm", [{"date": "2025-01-10", "ndvi": 0.5, "sources": ["S2"]}])
    finally:
        m.db = real
    stored = next(c for c in cap.calls if c[1] == "upsert")[2][0][0]
    assert stored["feature_geometry"] == "point" and stored["masking_version"] is None
    assert all(stored[k] is None for k in fm.PX_FEATURES)


@check
def constants_agree_across_python_js_sql():
    js = (ROOT / "frontend" / "src" / "lib" / "boundary.js").read_text(encoding="utf-8")
    loc = (ROOT / "frontend" / "src" / "lib" / "fieldloc.js").read_text(encoding="utf-8")
    sql = (ROOT / "supabase" / "migrations" / "20261204130000_field_boundaries.sql").read_text(encoding="utf-8")

    def js_num(name, text=js):
        return float(re.search(rf"export const {name} = ([0-9.]+)", text).group(1))

    assert js_num("MIN_AREA_HA") == b.MIN_AREA_HA
    assert js_num("MAX_AREA_HA") == b.MAX_AREA_HA
    assert js_num("MAX_VERTICES") == b.MAX_VERTICES
    assert js_num("EARTH_R") == b.EARTH_R
    box = {k: float(v) for k, v in re.findall(r"(min\w+|max\w+): ([0-9.]+)", loc)}
    assert (box["minLng"], box["minLat"], box["maxLng"], box["maxLat"]) == b.PUNJAB_BBOX
    env = ", ".join(str(v) for v in b.PUNJAB_BBOX)
    assert f"st_makeenvelope({env}, 4326)" in sql
    assert f"between {b.MIN_AREA_HA} and {b.MAX_AREA_HA:g}" in sql
    assert f"<= {b.MAX_VERTICES + 1}" in sql


if __name__ == "__main__":
    for fn in checks:
        fn()
        print(f"  OK  {fn.__name__}")
    print(f"\nfield-boundary self-check OK ({len(checks)} checks)")
