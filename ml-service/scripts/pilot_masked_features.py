"""Pilot, option A: season composite indices over the crop mask vs the whole district.

    python -m scripts.pilot_masked_features          # resumable

For rice rows in the rice-belt pilot districts and cotton rows in the cotton
belt (scripts.pilot_crop_masks), computes the production composite -- S2 SR,
<20% cloud, per-pixel cloud mask, median over the crop's own season window --
and reduces it TWICE in one call: over every pixel of the district (what the
production features do) and over the v3 crop-mask pixels only. Same composite,
same scale, same call; the mask is the only difference.

Writes experimental/crop_masks/masked_features.csv. Earth Engine reads only:
nothing goes to the database and no model is touched.
"""
from __future__ import annotations

import csv
import time
from pathlib import Path

import ee

from app.crops import INDEX_FEATURES, season_window
from app.gee import _mask_clouds, get_district_geometry, init, with_retry
from scripts.pilot_crop_masks import COTTON_DISTRICTS, RICE_DISTRICTS, SEASONS, crop_masks

OUT = Path(__file__).resolve().parents[2] / "experimental" / "crop_masks" / "masked_features.csv"
SCALE_M = 30
MIN_MASK_HA = 500   # below this the masked mean is a handful of fields; flagged, not used


def _indices(img):
    """The production index formulas, from app.gee.fetch_indices."""
    b2, b4, b8, b11, b12 = (img.select(b) for b in ("B2", "B4", "B8", "B11", "B12"))
    return ee.Image.cat([
        b8.subtract(b4).divide(b8.add(b4)),
        b8.subtract(b4).multiply(2.5).divide(b8.add(b4.multiply(6)).subtract(b2.multiply(7.5)).add(1)),
        b8.subtract(b11).divide(b8.add(b11)),
        b8.subtract(b4).multiply(1.5).divide(b8.add(b4).add(0.5)),
        b8.subtract(b12).divide(b8.add(b12)),
    ]).rename(list(INDEX_FEATURES))


def row(district, season, crop):
    geom = get_district_geometry(district)
    start, end = season_window(crop, season)
    comp = _indices(ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED").filterBounds(geom)
                    .filterDate(start, end).filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 20))
                    .map(_mask_clouds).median().divide(10000))
    mask = crop_masks(geom, int(season[:4]))[crop]
    img = ee.Image.cat([
        comp.rename([f"all_{k}" for k in INDEX_FEATURES]),
        comp.updateMask(mask).rename([f"mask_{k}" for k in INDEX_FEATURES]),
        mask.unmask(0).multiply(ee.Image.pixelArea()).divide(10_000).rename("mask_ha"),
    ])
    mean = ee.Reducer.mean().combine(ee.Reducer.sum(), sharedInputs=True)
    out = with_retry(lambda: img.reduceRegion(mean, geom, SCALE_M, maxPixels=1e11, tileScale=8).getInfo(),
                     what=f"masked features {district} {season} {crop}")
    rec = {"district": district, "season": season, "crop": crop,
           "mask_ha": round(out.get("mask_ha_sum") or 0, 1)}
    for k in INDEX_FEATURES:
        rec[f"all_{k}"] = out.get(f"all_{k}_mean")
        rec[f"mask_{k}"] = out.get(f"mask_{k}_mean") if rec["mask_ha"] >= MIN_MASK_HA else None
    return rec


def main():
    init()
    todo = [(d, s, "rice") for d in RICE_DISTRICTS for s in SEASONS]
    todo += [(d, s, "cotton") for d in COTTON_DISTRICTS for s in SEASONS]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if OUT.exists():
        with OUT.open(encoding="utf-8") as fh:
            done = {(r["district"], r["season"], r["crop"]) for r in csv.DictReader(fh)}
    cols = (["district", "season", "crop", "mask_ha"] + [f"all_{k}" for k in INDEX_FEATURES]
            + [f"mask_{k}" for k in INDEX_FEATURES])
    with OUT.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        if not done:
            w.writeheader()
        for i, key in enumerate(todo, 1):
            if key in done:
                continue
            t0 = time.time()
            rec = row(*key)
            w.writerow(rec)
            fh.flush()
            m = rec["mask_ndvi"]
            print(f"[{i:2d}/{len(todo)}] {key[0]:15s} {key[1]} {key[2]:6s} mask {rec['mask_ha']:>9,.0f} ha  "
                  f"ndvi all {rec['all_ndvi']:.3f}  mask {'-' if m is None else f'{m:.3f}'}  "
                  f"{time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
