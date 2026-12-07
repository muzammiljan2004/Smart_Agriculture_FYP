"""Crop-pixel masking inside a drawn field boundary.

A farmer's outline contains things that are not the crop: the track along one
side, a tube-well shed, a row of shisham trees, a water channel, and a band of
edge pixels that are half field and half road. Averaged in, each of them pulls
the indices toward a value no crop has. This module decides which pixels count.

Four steps, in this order, every one a named constant below:

  1. LAND COVER   Dynamic World per-pixel MODE label over the season window;
                  keep crops / bare ground (plus the two classes DW confuses
                  with young or flooded crops, see DW_KEEP). Fall back to ESA
                  WorldCover cropland when DW has no scene for the window.
  2. PERSISTENCE  drop pixels whose cloud-masked SEASONAL MAX NDVI never
                  passes PERSIST_NDVI. Never a per-date threshold: bare soil
                  before sowing and after harvest is the same field.
  3. EDGE         shrink the polygon inward by EDGE_M[sensor] to drop mixed
                  pixels -- unless that leaves fewer than MIN_VALID_PX, in
                  which case the unshrunk polygon is used and flagged.
  4. OUTLIERS     per date (or per composite window), drop pixels outside
                  median +/- MAD_K * MAD of the field's NDVI.

Steps 1-3 are STATIC for a season: one mask image. Step 4 runs per date.

The SAME `_stats()` reducer runs on a field's per-date images (inference, via
masked_field_series) and on a district's seasonal composite (training, via
masked_composite), so a feature computed for training is computed by the code
that computes it for a farm. The numpy functions at the top are the reference
implementation of the same steps for the offline tests.

The existing feature names (ndvi, evi, ndwi, savi, nbr) are the MEAN over the
masked pixels, as they were the mean over the circle before. Outlier rejection
feeds the new px_ columns; it does not silently redefine what the shipped
model was trained on. MASKING_VERSION goes into every row's feature_geometry
so rows from different masking can never be pooled.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np

MASKING_VERSION = "mask-v1"
POLYGON_MARKER = f"polygon:{MASKING_VERSION}"
POINT_MARKER = "point"

DW_COLLECTION = "GOOGLE/DYNAMICWORLD/V1"
DW_CLASSES = {"water": 0, "trees": 1, "grass": 2, "flooded_vegetation": 3, "crops": 4,
              "shrub_and_scrub": 5, "built": 6, "bare": 7, "snow_and_ice": 8}
# crops and bare are the brief. grass and flooded_vegetation are KEPT because
# DW labels young wheat as grass and a transplanted paddy as flooded
# vegetation for weeks; the persistence step removes anything that never
# greens. Dropped: water, trees, shrub_and_scrub, built, snow_and_ice.
DW_KEEP = ("crops", "bare", "grass", "flooded_vegetation")
DW_KEEP_IDS = tuple(DW_CLASSES[c] for c in DW_KEEP)

WORLDCOVER = "ESA/WorldCover/v200"
WORLDCOVER_KEEP = (40,)                     # 40 = cropland

PERSIST_NDVI = 0.3                          # seasonal max NDVI a crop pixel must exceed
EDGE_M = {"S2": 10, "LANDSAT": 30}          # inward shrink, metres
SCALE_M = {"S2": 10, "LANDSAT": 30}
MIN_VALID_PX = 10                           # 10 S2 pixels = 0.1 ha
MAD_K = 3.0
LOW_VALID_FRACTION = 0.5                    # below this: caveat + lower confidence
SMALL_FIELD_PX = 50                         # drawn field under 50 S2 pixels (0.5 ha): caveat
LOW_CONFIDENCE_WIDEN = 1.5                  # interval half-width multiplier on a weak mask

SIMPLIFY_VERTICES = 60                      # simplify server-side above this many corners
SIMPLIFY_TOL_M = 2.0
MAX_SCENE_CLOUD = 60                        # as app.field
# Per-date rows are fetched this many days per request. A whole season in one
# getInfo (~150 dates x four reductions each) ran past the 300 s deadline under
# Earth Engine's restricted mode and failed on every retry.
CHUNK_DAYS = 45

# Columns this module adds to a stored row. Both the inference store and the
# training CSV write exactly these, which the parity test asserts.
PX_FEATURES = ["px_ndvi_median", "px_ndvi_tmean", "px_outlier_frac"]
META_COLUMNS = ["feature_geometry", "masking_version", "valid_pixel_fraction",
                "effective_area_ha"]


class NothingValid(ValueError):
    """Every pixel in the field was excluded. Refuse rather than report."""


# ======================================================== numpy reference

def erode(inside, px):
    """Shrink a boolean mask inward by `px` pixels (4-neighbour, edges out)."""
    m = np.asarray(inside, bool)
    for _ in range(int(px)):
        p = np.pad(m, 1, constant_values=False)
        m = m & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
    return m


def landcover_keep(label, worldcover=None):
    """Keep mask from a DW mode label grid, or WorldCover when label is None."""
    if label is None:
        return np.isin(np.asarray(worldcover), WORLDCOVER_KEEP)
    return np.isin(np.asarray(label), DW_KEEP_IDS)


def static_mask(inside, ndvi_stack, label=None, worldcover=None, sensor="S2"):
    """Steps 1-3. Returns (mask, meta).

    `ndvi_stack` is [dates, rows, cols] of cloud-masked NDVI (NaN = cloud).
    """
    inside = np.asarray(inside, bool)
    lc = landcover_keep(label, worldcover)
    with np.errstate(all="ignore"):
        peak = np.nanmax(np.asarray(ndvi_stack, float), axis=0)
    persist = np.nan_to_num(peak, nan=-1.0) > PERSIST_NDVI
    keep = lc & persist

    px = math.ceil(EDGE_M[sensor] / SCALE_M[sensor])
    shrunk = erode(inside, px)
    edge_fallback = int((keep & shrunk).sum()) < MIN_VALID_PX
    mask = keep & (inside if edge_fallback else shrunk)
    return mask, _meta(mask, inside, sensor, edge_fallback, label is not None)


def _meta(mask, inside, sensor, edge_fallback, used_dw):
    total = int(np.asarray(inside).sum())
    n = int(np.asarray(mask).sum())
    return {
        "valid_px_static": n,
        "drawn_px": total,
        "valid_pixel_fraction": round(n / total, 4) if total else 0.0,
        "effective_area_ha": round(n * SCALE_M[sensor] ** 2 / 10_000, 4),
        "edge_fallback": bool(edge_fallback),
        "landcover_source": "dynamicworld" if used_dw else "worldcover",
    }


def robust_stats(values):
    """Step 4 on one date's masked NDVI values. NaNs are clouds, not pixels.

    mean   -> the existing `ndvi` column (all masked pixels)
    median -> px_ndvi_median
    tmean  -> px_ndvi_tmean: mean of pixels within median +/- MAD_K * MAD
    MAD == 0 (half the field identical) rejects nothing: a zero spread is not
    evidence that the other pixels are outliers.
    """
    v = np.asarray(values, float)
    v = v[np.isfinite(v)]
    if v.size == 0:
        return {"mean": None, "count": 0, "px_ndvi_median": None,
                "px_ndvi_tmean": None, "px_outlier_frac": None}
    med = float(np.median(v))
    mad = float(np.median(np.abs(v - med)))
    keep = np.ones_like(v, bool) if mad == 0 else np.abs(v - med) <= MAD_K * mad
    return {"mean": round(float(v.mean()), 4), "count": int(v.size),
            "px_ndvi_median": round(med, 4),
            "px_ndvi_tmean": round(float(v[keep].mean()), 4),
            "px_outlier_frac": round(1 - keep.sum() / v.size, 4)}


def caveats(meta, drawn_area_ha=None):
    """Prediction caveats and a confidence flag from a row's mask metadata."""
    out, low = [], False
    vpf = meta.get("valid_pixel_fraction")
    n = meta.get("valid_px")
    if vpf is not None and vpf < LOW_VALID_FRACTION:
        low = True
        out.append(f"Only {vpf:.0%} of the drawn field passed the crop mask (roads, "
                   f"buildings, trees, water and field edges are excluded). The forecast "
                   f"describes that part and is less certain.")
    if n is not None and n < MIN_VALID_PX:
        low = True
        out.append(f"Only {n} usable 10 m pixels remained on the imagery date, below "
                   f"the {MIN_VALID_PX} the extraction aims for.")
    if drawn_area_ha is not None and drawn_area_ha * 100 < SMALL_FIELD_PX:
        out.append(f"The field is small ({drawn_area_ha:.2f} ha, about "
                   f"{drawn_area_ha * 100:.0f} Sentinel-2 pixels), so a few mixed pixels "
                   f"weigh heavily in the average.")
    if meta.get("edge_fallback"):
        out.append("The field is too narrow to drop its edge pixels, so edges are "
                   "included and may mix in neighbouring land.")
    return out, low


# ============================================================ Earth Engine

def ee_region(geojson):
    """ee.Geometry for a validated ring, simplified if it is detailed."""
    import ee

    from app.gee import init

    init()
    g = ee.Geometry.Polygon(geojson["coordinates"], proj="EPSG:4326", geodesic=False)
    if len(geojson["coordinates"][0]) - 1 > SIMPLIFY_VERTICES:
        g = g.simplify(maxError=SIMPLIFY_TOL_M)
    return g


def _s2_ndvi(region, start, end):
    import ee

    from app.gee import _mask_clouds

    return (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
            .filterBounds(region).filterDate(str(start), str(end))
            .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", MAX_SCENE_CLOUD))
            .map(lambda img: _mask_clouds(img).divide(10000)
                 .normalizedDifference(["B8", "B4"]).rename("ndvi")))


def ee_static_mask(region, start, end, sensor="S2", scale=None):
    """Steps 1-3 server-side. Returns (mask image, region used, meta dict).

    No getInfo here: the meta values are ee.Numbers that the caller folds into
    its own single round trip, so masking adds no request of its own.

    `scale` is the grid the pixels are COUNTED on, and so the unit of
    valid_px_static and effective_area_ha. It defaults to the sensor's native
    pixel; the training composite passes its own 100 m reduction scale,
    because counting a 6,000 km2 district at 10 m took 207 s per row.
    """
    import ee

    dw = (ee.ImageCollection(DW_COLLECTION).filterBounds(region)
          .filterDate(str(start), str(end)).select("label"))
    dw_keep = dw.mode().remap(list(DW_KEEP_IDS), [1] * len(DW_KEEP_IDS), 0)
    wc_keep = (ee.ImageCollection(WORLDCOVER).first().select("Map")
               .remap(list(WORLDCOVER_KEEP), [1] * len(WORLDCOVER_KEEP), 0))
    used_dw = dw.size().gt(0)
    lc = ee.Image(ee.Algorithms.If(used_dw, dw_keep, wc_keep))

    s2 = _s2_ndvi(region, start, end)
    # An empty window's max() is an image with NO bands, and every operation
    # after it would fail. -1 everywhere instead: nothing persists, the field
    # masks out entirely, and the caller refuses with NothingValid.
    peak = ee.Image(ee.Algorithms.If(s2.size().gt(0), s2.max(),
                                     ee.Image.constant(-1).rename("ndvi"))).unmask(-1)
    keep = lc.eq(1).And(peak.gt(PERSIST_NDVI)).rename("keep")

    scale = scale or SCALE_M[sensor]
    shrunk = region.buffer(-EDGE_M[sensor], 1)
    count = lambda geom: ee.Number(keep.selfMask().reduceRegion(  # noqa: E731
        ee.Reducer.count(), geom, scale, maxPixels=int(1e9), bestEffort=True).get("keep", 0))
    n_shrunk = ee.Number(ee.Algorithms.If(shrunk.area(1).gt(0), count(shrunk), 0))
    fallback = n_shrunk.lt(MIN_VALID_PX)
    used = ee.Geometry(ee.Algorithms.If(fallback, region, shrunk))

    n_valid = count(used)
    drawn = ee.Number(ee.Image.constant(1).rename("keep").reduceRegion(
        ee.Reducer.count(), region, scale, maxPixels=int(1e9), bestEffort=True).get("keep", 0))
    meta = ee.Dictionary({
        "valid_px_static": n_valid,
        "drawn_px": drawn,
        "valid_pixel_fraction": ee.Algorithms.If(drawn.gt(0), n_valid.divide(drawn), 0),
        "effective_area_ha": n_valid.multiply(scale * scale).divide(10_000),
        "edge_fallback": fallback,
        "landcover_source": ee.Algorithms.If(used_dw, "dynamicworld", "worldcover"),
    })
    return keep.selfMask(), used, meta


def _stats(img, mask, region, scale, bands):
    """The shared reducer: means + count, NDVI median, MAD-trimmed NDVI mean.

    Three reduceRegion passes because MAD needs the median first and the
    trimmed mean needs the MAD. All three are server-side expressions inside
    the caller's single getInfo.
    """
    import ee

    def num(d, key, default):
        # A fully clouded date returns the key WITH a null value, so
        # Dictionary.get's default never fires. Test for null explicitly --
        # not with If(v, ...), which would also treat a real 0.0 as missing.
        v = ee.Dictionary(d).get(key, None)
        return ee.Number(ee.Algorithms.If(ee.Algorithms.IsEqual(v, None), default, v))

    m = img.select(list(bands)).updateMask(mask)
    kw = dict(geometry=region, scale=scale, maxPixels=int(1e9), bestEffort=True)
    base = m.reduceRegion(ee.Reducer.mean().combine(ee.Reducer.count(), None, True), **kw)
    med = num(m.select("ndvi").reduceRegion(ee.Reducer.median(), **kw), "ndvi", -9)
    dev = m.select("ndvi").subtract(med).abs()
    mad = num(dev.reduceRegion(ee.Reducer.median(), **kw), "ndvi", 0)
    keep = dev.lte(mad.multiply(MAD_K)).Or(ee.Image.constant(mad.eq(0)))
    trimmed = ee.Dictionary(m.select("ndvi").updateMask(keep).reduceRegion(
        ee.Reducer.mean().combine(ee.Reducer.count(), None, True), **kw))
    n_all = num(base, "ndvi_count", 0)
    n_kept = num(trimmed, "ndvi_count", 0)
    return ee.Dictionary(base).combine({
        "px_ndvi_median": ee.Algorithms.If(n_all.gt(0), med, None),
        "px_ndvi_tmean": trimmed.get("ndvi_mean", None),
        "px_outlier_frac": ee.Algorithms.If(n_all.gt(0),
                                            ee.Number(1).subtract(n_kept.divide(n_all)), None),
    })


def _row(p, bands):
    def r(v, k=4):
        return None if v is None else round(float(v), k)
    vals = {b: r(p.get(f"{b}_mean")) for b in bands}
    return {**vals, "valid_px": int(p.get("ndvi_count") or 0),
            "px_ndvi_median": r(p.get("px_ndvi_median")),
            "px_ndvi_tmean": r(p.get("px_ndvi_tmean")),
            "px_outlier_frac": r(p.get("px_outlier_frac"))}


def _meta_out(meta):
    meta = {k: meta.get(k) for k in ("valid_px_static", "drawn_px", "valid_pixel_fraction",
                                     "effective_area_ha", "edge_fallback", "landcover_source")}
    meta["valid_pixel_fraction"] = round(float(meta["valid_pixel_fraction"] or 0), 4)
    meta["effective_area_ha"] = round(float(meta["effective_area_ha"] or 0), 4)
    meta["edge_fallback"] = bool(meta["edge_fallback"])
    meta["feature_geometry"] = POLYGON_MARKER
    meta["masking_version"] = MASKING_VERSION
    return meta


def date_chunks(start, end, days=CHUNK_DAYS):
    """[(a, b), ...] ISO pairs covering [start, end) with no gap or overlap,
    in the half-open form ee's filterDate takes."""
    a, end = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])
    out = []
    while a < end:
        b = min(a + timedelta(days=days), end)
        out.append((a.isoformat(), b.isoformat()))
        a = b
    return out


def _fetch(meta, col, to_feature, start, end, what):
    """(meta, [feature dicts]): the static mask summary in one request, then the
    per-date rows CHUNK_DAYS at a time, each its own request with its own retry
    and deadline. No rows are fetched for a mask with nothing valid in it."""
    import time

    import ee

    from app import gee
    from app.gee import with_retry

    t0 = time.monotonic()
    m = with_retry(lambda: ee.Dictionary(meta).getInfo(), what=f"{what} mask")
    if not m.get("valid_px_static"):
        return m, []
    feats = []
    for a, b in date_chunks(start, end):
        if gee.INTERACTIVE and time.monotonic() - t0 > gee.INTERACTIVE_BUDGET_SECONDS:
            raise TimeoutError(f"{what} still incomplete after "
                               f"{gee.INTERACTIVE_BUDGET_SECONDS}s")
        sub = col.filterDate(a, b)
        feats += with_retry(
            lambda: ee.FeatureCollection(sub.map(to_feature)).toList(400).getInfo(),
            what=f"{what} {a}..{b}")
    return m, feats


def masked_field_series(geojson, start, end):
    """Sentinel-2 per-date rows over the masked polygon, plus the static meta.

    Rows carry the same keys app.field.sentinel2_series returns, plus
    PX_FEATURES and META_COLUMNS. ONE getInfo for rows and meta together.
    """
    import ee

    from app.crops import INDEX_FEATURES
    from app.field import _by_date, _mask_and_index

    region = ee_region(geojson)
    mask, used, meta = ee_static_mask(region, start, end, "S2")
    col = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
           .filterBounds(region).filterDate(str(start), str(end))
           .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", MAX_SCENE_CLOUD))
           .map(_mask_and_index))

    def to_feature(img):
        return ee.Feature(None, _stats(img, mask, used, SCALE_M["S2"], INDEX_FEATURES)
                          .set("date", ee.Date(img.get("system:time_start")).format("YYYY-MM-dd"))
                          .set("cloud_pct", img.get("CLOUDY_PIXEL_PERCENTAGE")))

    # toList, not the FeatureCollection itself: a FeatureCollection can
    # serialise as its schema only -- no features. 400 bounds each chunk.
    meta_raw, feats = _fetch(meta, col, to_feature, start, end, "masked field series")
    m = _meta_out(meta_raw)
    if not m["valid_px_static"]:
        raise NothingValid(
            "No crop pixels remain inside this boundary after excluding roads, buildings, "
            "trees, water and ground that never turned green this season. Check the "
            "boundary is drawn on the field itself.")

    rows = []
    for f in feats:
        p = f["properties"]
        row = _row(p, INDEX_FEATURES)
        if all(row[k] is None for k in INDEX_FEATURES):
            continue
        rows.append({"date": p["date"], **row,
                     "cloud_pct": None if p.get("cloud_pct") is None else round(float(p["cloud_pct"]), 1),
                     "source": "S2", **{k: m[k] for k in META_COLUMNS}})
    return _by_date(rows), m


def masked_polygon_series(geojson, start, end, radar=True):
    """masked_field_series + Sentinel-1 over the drawn polygon, merged on date.

    The polygon counterpart of app.field.field_series. Every row, radar-only
    dates included, carries the masking columns, so a stored row always says
    which geometry and masking produced it.
    """
    from app.field import merge_series, sentinel1_series
    from app.gee import NoImagery

    s2, meta = masked_field_series(geojson, start, end)
    s1 = (sentinel1_series(None, None, None, start, end, geom=ee_region(geojson))
          if radar else [])
    if not s2 and not s1:
        raise NoImagery(f"no Sentinel-2 or Sentinel-1 observations for this field in "
                        f"{start}..{end}.")
    rows = merge_series(s2, s1, extra_keys=tuple(PX_FEATURES) + tuple(META_COLUMNS))
    for r in rows:
        r.update({k: meta[k] for k in META_COLUMNS})
    return rows, meta


def masked_landsat_series(geojson, start, end):
    """Landsat 8/9 per-date rows over the masked polygon (30 m edge shrink).

    Same static mask steps and the same _stats reducer as Sentinel-2, on the
    Landsat grid. The land-cover and persistence layers are 10 m and are read
    at 30 m by the reduction, nearest-neighbour.
    """
    import ee

    from app import landsat
    from app.field import _by_date

    region = ee_region(geojson)
    mask, used, meta = ee_static_mask(region, start, end, "LANDSAT")
    col = landsat.collection(region, start, end)
    bands = landsat.BAND_NAMES

    def to_feature(img):
        return ee.Feature(None, _stats(img, mask, used, SCALE_M["LANDSAT"], bands)
                          .set("date", ee.Date(img.get("system:time_start")).format("YYYY-MM-dd"))
                          .set("cloud_pct", img.get("CLOUD_COVER"))
                          .set("spacecraft", img.get("SPACECRAFT_ID")))

    meta_raw, feats = _fetch(meta, col, to_feature, start, end, "masked landsat series")
    m = _meta_out(meta_raw)
    if not m["valid_px_static"]:
        raise NothingValid("No crop pixels remain inside this boundary at Landsat's 30 m "
                           "resolution after masking.")
    rows = []
    for f in feats:
        p = f["properties"]
        row = _row(p, bands)
        if all(row[k] is None for k in landsat.INDICES):
            continue
        rows.append({"date": p["date"], **row,
                     "cloud_pct": None if p.get("cloud_pct") is None else round(float(p["cloud_pct"]), 1),
                     "spacecraft": p.get("spacecraft"), **{k: m[k] for k in META_COLUMNS}})
    return _by_date(rows), m


def masked_composite(region, start, end, scale):
    """Training: the seasonal median composite of a REGION, masked the same way.

    app.gee.fetch_indices with steps 1-4 inserted, through the same _stats()
    the field path uses. Returns the fetch_indices keys + PX_FEATURES + meta.
    """
    import ee

    from app.crops import INDEX_FEATURES
    from app.field import _mask_and_index
    from app.gee import NoImagery, with_retry

    mask, used, meta = ee_static_mask(region, start, end, "S2", scale=scale)
    col = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
           .filterBounds(region).filterDate(str(start), str(end))
           .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 20))   # fetch_indices' cut
           .map(_mask_and_index))
    raw = with_retry(lambda: ee.Dictionary({
        "n": col.size(), "meta": meta,
        "stats": _stats(col.median(), mask, used, scale, INDEX_FEATURES),
        "t": col.aggregate_max("system:time_start")}).getInfo(),
        what="masked composite")
    if not raw["n"]:
        raise NoImagery(f"no Sentinel-2 scenes in {start}..{end}")
    m = _meta_out(raw["meta"])
    return {**_row(raw["stats"], INDEX_FEATURES), "n_images": raw["n"],
            **{k: m[k] for k in META_COLUMNS}}, m


def mask_preview(geojson, start, end, dimensions=512):
    """(png bytes, [[s, w], [n, e]], meta): kept pixels green, excluded red."""
    import urllib.request

    import ee

    from app.gee import GEE_TIMEOUT_SECONDS, with_retry

    region = ee_region(geojson)
    mask, used, meta = ee_static_mask(region, start, end, "S2")
    inside = ee.Image.constant(1).clip(region)
    vis = (inside.where(mask.unmask(0).eq(1).And(ee.Image.constant(1).clip(used)), 2)
           .selfMask().visualize(min=1, max=2, palette=["d94141", "2f9e44"]))
    bounds = region.bounds(1)
    got = with_retry(lambda: ee.Dictionary({
        "meta": meta, "bounds": bounds.coordinates()}).getInfo(), what="mask preview meta")
    url = with_retry(lambda: vis.getThumbURL({"region": bounds, "dimensions": dimensions,
                                              "format": "png"}), what="mask preview url")

    def _get():
        with urllib.request.urlopen(url, timeout=GEE_TIMEOUT_SECONDS) as r:
            return r.read()

    png = with_retry(_get, what="mask preview png")
    ring = got["bounds"][0]
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return png, [[min(ys), min(xs)], [max(ys), max(xs)]], _meta_out(got["meta"])
