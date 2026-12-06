"""Landsat 8/9 Collection 2 Level 2 -- a second optical source beside Sentinel-2.

    python -m app.landsat        # live check, needs GEE auth

What it adds that Sentinel-2 cannot: ST_B10, a surface temperature, and a
second set of revisits (L8 and L9 are 8 days apart, each on a 16-day cycle).
What it costs: 30 m pixels against Sentinel-2's 10 m, so a 1 ha field is ~11
Landsat pixels where Sentinel-2 sees ~100.

THE SCALING IS NOT OPTIONAL. C2 L2 ships packed integers. Reflectance is
DN * 0.0000275 - 0.2 and temperature is DN * 0.00341802 + 149.0 Kelvin -- the
OFFSET matters as much as the scale: dividing by 10000 the way Sentinel-2 is
handled gives reflectances near 1.0 everywhere and an NDVI that looks
plausible and is wrong.

Every constant below is used twice: by the Earth Engine image functions and by
the numpy reference functions (scale_sr, scale_st_k, qa_clear) that the
offline tests exercise. One table, two consumers, so the tested formula is the
shipped formula.

Band names are mapped to the Sentinel-2 roles (blue, green, red, nir, swir1,
swir2) so the index definitions read the same as app.gee's. NOT the same
feature names: every Landsat column is prefixed ls_ in app.landsat_features,
so nothing here can be mistaken for -- or silently replace -- an S2 feature.
"""
from __future__ import annotations

import numpy as np

COLLECTIONS = ("LANDSAT/LC08/C02/T1_L2", "LANDSAT/LC09/C02/T1_L2")

# Role -> C2 L2 band. Matches Sentinel-2's B2/B3/B4/B8/B11/B12 roles.
BANDS = {"blue": "SR_B2", "green": "SR_B3", "red": "SR_B4",
         "nir": "SR_B5", "swir1": "SR_B6", "swir2": "SR_B7"}

SR_SCALE, SR_OFFSET = 0.0000275, -0.2
ST_SCALE, ST_OFFSET = 0.00341802, 149.0
KELVIN_0C = 273.15

# Valid ranges AFTER scaling. Pixels outside are MASKED, not clamped: a
# reflectance of -0.05 is a retrieval failure (deep shadow, water glint,
# atmospheric over-correction), and clamping it to 0 would invent a dark pixel
# that then pulls the field mean down. USGS gives the valid SR DN range as
# 7273..43636, which is 0.0..1.0 after scaling.
SR_VALID = (0.0, 1.0)
# 250-345 K is -23..72 C: wider than anything a Punjab field surface reaches,
# narrow enough to drop the fill (DN 0 -> 149 K) and saturated edge pixels.
ST_VALID_K = (250.0, 345.0)

# QA_PIXEL bits that REJECT a pixel. Bit 0 (fill) is not in the brief's list
# but a fill pixel has no data at all, so keeping it would be a bug.
QA_REJECT_BITS = {"fill": 0, "dilated_cloud": 1, "cirrus": 2, "cloud": 3,
                  "cloud_shadow": 4, "snow": 5}
QA_REJECT_MASK = sum(1 << b for b in QA_REJECT_BITS.values())     # 0b111111 = 63

# Scene-level cut. Loose on purpose, as app.field does for Sentinel-2: a
# 185 km Landsat scene's CLOUD_COVER says little about one field or district,
# and QA_PIXEL removes the actual cloud per pixel. Landsat revisits half as
# often as Sentinel-2, so a strict scene cut costs proportionally more.
MAX_SCENE_CLOUD = 60

# Native resolution. Finer only resamples.
FIELD_SCALE_M = 30

# Landsat 8 C2 L2 begins in April 2013; Landsat 9 in late 2021. The L9 date
# matters for modelling: observation counts roughly double from rabi 2021-22,
# which is exactly where the production holdout begins.
L8_START = "2013-04-11"
L9_START = "2021-10-31"

INDICES = ("ndvi", "ndwi", "ndmi", "evi")
BAND_NAMES = (*INDICES, "lst_k", "lst_c")


# ------------------------------------------------------------- numpy reference

def scale_sr(dn):
    """Surface reflectance from C2 L2 SR_B* digital numbers."""
    return np.asarray(dn, dtype=float) * SR_SCALE + SR_OFFSET


def scale_st_k(dn):
    """Surface temperature in Kelvin from ST_B10 digital numbers."""
    return np.asarray(dn, dtype=float) * ST_SCALE + ST_OFFSET


def k_to_c(k):
    return np.asarray(k, dtype=float) - KELVIN_0C


def qa_clear(qa):
    """True where no rejecting QA_PIXEL bit is set."""
    return (np.asarray(qa, dtype=np.int64) & QA_REJECT_MASK) == 0


def sr_valid(sr):
    sr = np.asarray(sr, dtype=float)
    return (sr >= SR_VALID[0]) & (sr <= SR_VALID[1])


def st_valid(k):
    k = np.asarray(k, dtype=float)
    return (k >= ST_VALID_K[0]) & (k <= ST_VALID_K[1])


def indices_np(blue, green, red, nir, swir1):
    """The four indices on scaled reflectance arrays. Same formulas as ee_indices.

    NDMI is (NIR - SWIR1)/(NIR + SWIR1): Gao's moisture index, which is the
    SAME formula app.gee calls `ndwi` for Sentinel-2. Landsat's `ndwi` here is
    McFeeters' (Green - NIR)/(Green + NIR) instead -- surface water, which
    reads about -0.5 over a crop and rises over a flooded paddy. Computing
    Gao's twice under two names would add a duplicate column, not information.
    Neither is named plain `ndwi`: both carry the ls_ prefix downstream, so the
    S2 `ndwi` feature keeps its meaning.
    """
    blue, green, red, nir, swir1 = (np.asarray(a, dtype=float)
                                    for a in (blue, green, red, nir, swir1))
    with np.errstate(divide="ignore", invalid="ignore"):
        return {
            "ndvi": (nir - red) / (nir + red),
            "ndwi": (green - nir) / (green + nir),
            "ndmi": (nir - swir1) / (nir + swir1),
            "evi": 2.5 * (nir - red) / (nir + 6 * red - 7.5 * blue + 1),
        }


# ------------------------------------------------------------- Earth Engine

def collection(region, start, end, max_cloud=MAX_SCENE_CLOUD):
    """L8 + L9 C2 L2, merged, filtered, each image scaled/masked/indexed."""
    import ee

    from app.gee import init

    init()
    col = ee.ImageCollection(COLLECTIONS[0]).merge(ee.ImageCollection(COLLECTIONS[1]))
    return (col.filterBounds(region)
            .filterDate(str(start), str(end))
            .filter(ee.Filter.lt("CLOUD_COVER", max_cloud))
            .map(ee_indices))


def ee_indices(img):
    """Scale, mask and index one C2 L2 scene. Bands: BAND_NAMES.

    The reflectance indices and LST carry separate masks: a pixel with valid
    ST but one out-of-range SR band keeps its temperature, and vice versa.
    Both share the QA_PIXEL mask.
    """
    import ee

    clear = img.select("QA_PIXEL").bitwiseAnd(QA_REJECT_MASK).eq(0)

    roles = list(BANDS)
    sr = (img.select([BANDS[r] for r in roles]).multiply(SR_SCALE).add(SR_OFFSET)
          .rename(roles))
    sr_ok = (sr.gte(SR_VALID[0]).And(sr.lte(SR_VALID[1]))
             .reduce(ee.Reducer.min()))          # every band in range
    sr = sr.updateMask(clear.And(sr_ok))

    blue, green, red, nir, swir1 = (sr.select(b) for b in
                                    ("blue", "green", "red", "nir", "swir1"))
    ndvi = nir.subtract(red).divide(nir.add(red))
    ndwi = green.subtract(nir).divide(green.add(nir))
    ndmi = nir.subtract(swir1).divide(nir.add(swir1))
    evi = (nir.subtract(red).multiply(2.5)
           .divide(nir.add(red.multiply(6)).subtract(blue.multiply(7.5)).add(1)))

    st_k = img.select("ST_B10").multiply(ST_SCALE).add(ST_OFFSET)
    st_k = st_k.updateMask(clear.And(st_k.gte(ST_VALID_K[0])).And(st_k.lte(ST_VALID_K[1])))
    st_c = st_k.subtract(KELVIN_0C)

    return (ee.Image.cat([ndvi, ndwi, ndmi, evi, st_k, st_c])
            .rename(list(BAND_NAMES))
            .copyProperties(img, ["system:time_start", "CLOUD_COVER", "SPACECRAFT_ID"]))


def landsat_series(lat, lng, area_hectares, start, end, max_cloud=MAX_SCENE_CLOUD):
    """[{date, ndvi, ndwi, ndmi, evi, lst_k, lst_c, cloud_pct, valid_px, spacecraft}].

    The per-field counterpart of app.field.sentinel2_series: same geometry
    (field_geometry, the circle sized from area_hectares), same single
    round trip, same retry/deadline via app.gee.with_retry, same same-date
    collapse. Rows where every reflectance index is null are dropped -- a
    fully masked scene is an absence of observation.
    """
    import ee

    from app.field import _by_date, _round, field_geometry
    from app.gee import with_retry

    geom = field_geometry(lat, lng, area_hectares)
    col = collection(geom, start, end, max_cloud)
    reducer = ee.Reducer.mean().combine(ee.Reducer.count(), None, True)

    def to_feature(img):
        stats = img.reduceRegion(reducer, geom, FIELD_SCALE_M,
                                 maxPixels=int(1e8), bestEffort=True)
        return ee.Feature(None, stats
                          .set("date", ee.Date(img.get("system:time_start")).format("YYYY-MM-dd"))
                          .set("cloud_pct", img.get("CLOUD_COVER"))
                          .set("spacecraft", img.get("SPACECRAFT_ID")))

    raw = with_retry(lambda: ee.FeatureCollection(col.map(to_feature)).getInfo(),
                     what="landsat field series")
    return _rows_from_properties([f["properties"] for f in raw.get("features", [])],
                                 _round, _by_date)


def _rows_from_properties(props, _round, _by_date):
    rows = []
    for p in props:
        vals = {k: _round(p.get(f"{k}_mean")) for k in INDICES}
        if all(v is None for v in vals.values()):
            continue
        rows.append({
            "date": p["date"], **vals,
            "lst_k": _round(p.get("lst_k_mean"), 2),
            "lst_c": _round(p.get("lst_c_mean"), 2),
            "cloud_pct": _round(p.get("cloud_pct"), 1),
            "valid_px": int(p.get("ndvi_count") or 0),
            "spacecraft": p.get("spacecraft"),
        })
    return _by_date(rows)


if __name__ == "__main__":
    # Live check over the same built-up-vs-crop ground app.field was tuned on:
    # a Sheikhupura wheat pin across rabi 2024-25.
    rows = landsat_series(31.70, 73.98, 5.0, "2024-12-01", "2025-03-15")
    print(f"{len(rows)} Landsat observations")
    for r in rows[:6]:
        print(r)
    assert rows, "no Landsat observations for a rabi window -- collection or filter is wrong"
    nd = [r["ndvi"] for r in rows if r["ndvi"] is not None]
    assert max(nd) < 1 and min(nd) > -1, nd
    lst = [r["lst_c"] for r in rows if r["lst_c"] is not None]
    assert lst and all(-10 < t < 60 for t in lst), f"LST implausible for Punjab winter: {lst}"
    assert {r["spacecraft"] for r in rows} <= {"LANDSAT_8", "LANDSAT_9"}
    print("landsat live check OK")
