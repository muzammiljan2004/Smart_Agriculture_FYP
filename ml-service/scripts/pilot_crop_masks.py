"""Pilot: crop-specific masks for rice and cotton, checked against PBS areas.

Run:
    python -m scripts.pilot_crop_masks --one        # time a single district-season
    python -m scripts.pilot_crop_masks              # full pilot, resumable

Writes experimental/crop_masks/area_check.csv. Reads Earth Engine only;
nothing goes to the database and no model is touched.

WHY: training features average the whole district, so a crop covering a few
percent of it is invisible (see the per-crop analysis). The fix is to average
only over that crop's pixels -- which first needs a map of them. This pilot
builds the map from each crop's seasonal signature and checks it against the
area PBS reports, BEFORE any feature is re-extracted.

THE RULES ARE FIXED IN ADVANCE, not tuned per season or district. Tuning the
thresholds until mapped area matches PBS would make the area check circular.

  rice    flooded at transplanting (Sentinel-1 VV below FLOOD_VV_DB on at
          least FLOOD_PASSES passes, Jun 1 - Aug 15), green peak Aug - early
          Oct, bare again by Dec
  cotton  NOT flooded, bare in May (just sown -- this also excludes
          sugarcane, which is green in May), green peak Aug - early Oct,
          still green late Oct - early Nov (rice is cut by then)

Both run on cropland only (Dynamic World crops or flooded vegetation), in every
pilot district: a rice district reporting cotton, or the reverse, is the
specificity check.

RULES v2 (area_check_v2.csv). v1 (area_check.csv) tested flooding with the
VH minimum below -21 dB. Bare and just-sown soil is ALSO dark in VH, so in the
cotton belt ~40% of all kharif cropland read as flooded: rice was mapped at
2.2x PBS there and cotton at 0.14x. VV separates standing water from bare soil;
requiring two passes drops single-date speckle. Cotton's late-green threshold
fell 0.45 -> 0.35 (it is defoliated and picked from late October) and its
December test was dropped (the wheat sown after it is already emerging).
RULES v3 (also written to area_check_v2.csv; v2 was never run in full).
v2's VV < -17 dB on two passes was too strict: transplanted paddy with
seedlings is not open water, and Sheikhupura rice fell to 92k ha (PBS 240k),
the rest reading as cotton. Over kharif-green cropland in 2020, the season's
VV minimum had median -15.4 dB in Sheikhupura (rice) and -11.9 in Bahawalpur
(cotton, p10 -14.4), so the flood test is VV minimum below -14.5 dB.
Calibrated on Sheikhupura and Bahawalpur 2020-21, CALIBRATION seasons:
thresholds are judged on 2017-18..2020-21 and agreement is reported on
2021-22..2024-25 only.
"""
from __future__ import annotations

import argparse
import csv
import time
from pathlib import Path

import ee

from app.gee import _mask_clouds, get_district_geometry, init, with_retry

OUT = Path(__file__).resolve().parents[2] / "experimental" / "crop_masks" / "area_check_v2.csv"
PBS = Path(__file__).resolve().parents[1] / "data" / "PBS_all_crops.csv"

RICE_DISTRICTS = ["Gujranwala", "Sheikhupura", "Sialkot", "Hafizabad", "Narowal", "Okara"]
COTTON_DISTRICTS = ["Bahawalnagar", "Bahawalpur", "Rahim Yar Khan", "Lodhran", "Khanewal", "Multan"]
SEASONS = ["2017-18", "2018-19", "2019-20", "2020-21", "2021-22", "2022-23", "2023-24", "2024-25"]

FLOOD_VV_DB = -14.5     # see RULES v3 in the docstring
FLOOD_PASSES = 1
PEAK_NDVI = 0.6         # a full kharif canopy
BARE_NDVI = 0.3         # bare or just-sown soil
LATE_GREEN_NDVI = 0.35  # cotton still standing after rice harvest
DEC_BARE_NDVI = 0.45    # rice is off the field by December; sugarcane is not
SCALE_M = 30            # area accounting; 10 m would cost ~9x the compute
CALIBRATION = SEASONS[:4]   # thresholds judged here
VALIDATION = SEASONS[4:]    # agreement reported here only

def _or_empty(col, img):
    """`img`, or an all-masked image when `col` is empty. A window with no
    usable scene otherwise yields a band-less image that fails the comparison
    (Lodhran 2018-19 crashed v1); masked pixels simply never pass a rule."""
    empty = ee.Image.constant(0).updateMask(ee.Image.constant(0))   # all-masked: counts as "no"
    return ee.Image(ee.Algorithms.If(col.size().gt(0), img, empty))


def _toa_clear(img):
    """QA60 cloud and cirrus bits, the only cloud flags the TOA product has."""
    qa = img.select("QA60")
    return img.updateMask(qa.bitwiseAnd(1 << 10).eq(0).And(qa.bitwiseAnd(1 << 11).eq(0)))


def _ndvi(geom, start, end, reducer):
    """Surface-reflectance NDVI, with top-of-atmosphere NDVI ONLY where
    surface reflectance has no clear pixel. The SR archive has a processing
    gap in Aug-Sep 2018 (8 scenes over Bahawalpur vs 130 in 2019, while TOA
    has the full set), which zeroed every 2018-19 mask. TOA NDVI reads a few
    hundredths lower; it fills holes and never replaces an SR value."""
    def col(name, clear):
        return (ee.ImageCollection(name).filterBounds(geom).filterDate(start, end)
                .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 60))
                .map(clear).map(lambda i: i.normalizedDifference(["B8", "B4"])))
    sr, toa = col("COPERNICUS/S2_SR_HARMONIZED", _mask_clouds), col("COPERNICUS/S2_HARMONIZED", _toa_clear)
    return _or_empty(sr, sr.reduce(reducer)).unmask(_or_empty(toa, toa.reduce(reducer)))


def crop_masks(geom, year: int) -> dict:
    """{"rice": mask, "cotton": mask} for the kharif season sown in `year`."""
    y = str(year)
    vv = (ee.ImageCollection("COPERNICUS/S1_GRD").filterBounds(geom)
          .filterDate(f"{y}-06-01", f"{y}-08-15")
          .filter(ee.Filter.eq("instrumentMode", "IW"))
          .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VV"))
          .select("VV"))
    flooded = _or_empty(vv, vv.map(lambda i: i.focalMedian(30, "circle", "meters")
                                   .lt(FLOOD_VV_DB)).sum()).gte(FLOOD_PASSES)
    may = _ndvi(geom, f"{y}-05-01", f"{y}-06-10", ee.Reducer.median())
    peak = _ndvi(geom, f"{y}-08-01", f"{y}-10-05", ee.Reducer.max())
    late = _ndvi(geom, f"{y}-10-20", f"{y}-11-10", ee.Reducer.median())
    dec = _ndvi(geom, f"{y}-12-01", f"{y}-12-31", ee.Reducer.median())
    label = (ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1").filterBounds(geom)
             .filterDate(f"{y}-06-01", f"{y}-11-01").select("label").mode())
    cropland = label.eq(4).Or(label.eq(3))
    rice = cropland.And(flooded).And(peak.gt(PEAK_NDVI)).And(dec.lt(DEC_BARE_NDVI))
    cotton = (cropland.And(flooded.Not()).And(may.lt(BARE_NDVI)).And(peak.gt(PEAK_NDVI))
              .And(late.gt(LATE_GREEN_NDVI)))
    return {"rice": rice, "cotton": cotton}


def mapped_area_ha(district: str, season: str) -> dict:
    geom = get_district_geometry(district)
    masks = crop_masks(geom, int(season[:4]))
    img = ee.Image.cat([masks[c].unmask(0).rename(c) for c in ("rice", "cotton")]).multiply(
        ee.Image.pixelArea())
    out = with_retry(lambda: img.reduceRegion(
        ee.Reducer.sum(), geom, SCALE_M, maxPixels=1e11, tileScale=8).getInfo(),
        what=f"crop masks {district} {season}")
    return {c: round((out.get(c) or 0) / 10_000, 1) for c in ("rice", "cotton")}


def pbs_areas() -> dict:
    with PBS.open(encoding="utf-8-sig") as fh:
        return {(r["District"], r["Season"], r["Crop"]): float(r["Area (ha)"] or 0)
                for r in csv.DictReader(fh) if r["Crop"] in ("rice", "cotton")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--one", action="store_true", help="time one district-season and stop")
    ap.add_argument("--seasons", choices=("calibration", "validation", "all"), default="all",
                    help="run the calibration seasons first and judge the rules there; "
                         "validation seasons are for reporting only")
    args = ap.parse_args()
    seasons = {"calibration": CALIBRATION, "validation": VALIDATION, "all": SEASONS}[args.seasons]
    init()
    pbs = pbs_areas()
    if args.one:
        t0 = time.time()
        a = mapped_area_ha("Sheikhupura", "2020-21")
        print(f"Sheikhupura 2020-21  mapped {a}  PBS rice {pbs.get(('Sheikhupura', '2020-21', 'rice'))}"
              f"  cotton {pbs.get(('Sheikhupura', '2020-21', 'cotton'))}  ({time.time() - t0:.0f}s)")
        return

    OUT.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if OUT.exists():
        with OUT.open(encoding="utf-8") as fh:
            done = {(r["district"], r["season"]) for r in csv.DictReader(fh)}
    new = not OUT.exists()
    with OUT.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["district", "season", "belt", "rice_mapped_ha", "rice_pbs_ha",
                        "cotton_mapped_ha", "cotton_pbs_ha"])
        for belt, districts in (("rice", RICE_DISTRICTS), ("cotton", COTTON_DISTRICTS)):
            for d in districts:
                for s in seasons:
                    if (d, s) in done:
                        continue
                    t0 = time.time()
                    a = mapped_area_ha(d, s)
                    w.writerow([d, s, belt, a["rice"], pbs.get((d, s, "rice"), ""),
                                a["cotton"], pbs.get((d, s, "cotton"), "")])
                    fh.flush()
                    print(f"{d:15s} {s}  rice {a['rice']:>9,.0f} (PBS {pbs.get((d, s, 'rice'), 0):>9,.0f})"
                          f"  cotton {a['cotton']:>9,.0f} (PBS {pbs.get((d, s, 'cotton'), 0):>9,.0f})"
                          f"  {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
