"""Per-date district Landsat 8/9 observations, the raw material for ls_* features.

    python -m scripts.fetch_landsat_observations --dry-run
    python -m scripts.fetch_landsat_observations --limit 2
    python -m scripts.fetch_landsat_observations            # the full run

Writes data/landsat_observations_raw.csv. Touches nothing else -- not the
database, not training_data_real.csv, not model.pkl.

The Landsat counterpart of scripts.fetch_temporal_observations, and built the
same way on purpose so the two sensors are comparable row for row:

  * the plan comes from training_data_real.csv, so coverage is exactly the
    rows the production model trains on;
  * the same GAUL district polygons (district_fc), the same crop windows
    (season_window), the same 500 m reduction scale and the same
    stack-dates-as-bands single request per block;
  * the same retry/deadline (app.gee.with_retry) and the same degrade-don't-
    lose fallback on Earth Engine limits.

ONE REQUEST PER WINDOW, NOT PER CROP. Wheat and barley share 12-01..03-15, so
fetching per crop-season would ask for the same pixels twice. Units are keyed
by (start, end) and the rows are written once per crop that maps to the
window. Resumable on (crop, season), like the S2 fetch.
"""
import argparse
import csv
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import ee

from app import landsat
from app.crops import season_window
from app.gee import NoImagery, gaul_lookup, init, norm_district, with_retry
from scripts.fetch_temporal_observations import (DATE_CHUNKS, DELAY_SECONDS,
                                                 FALLBACK_SCALES, SCALE_M,
                                                 TILE_SCALES, _is_limit,
                                                 district_fc, plan_units)

DATA = Path(__file__).resolve().parents[1] / "data"
OUT_CSV = DATA / "landsat_observations_raw.csv"

FIELDNAMES = ["crop", "season", "district", "date", *landsat.BAND_NAMES,
              "cloud_pct", "valid_px", "spacecraft", "scale_m"]


def plan_windows(units):
    """{(start, end): {"keys": [(crop, season)], "districts": set}}."""
    out = {}
    for (crop, season), names in units.items():
        w = out.setdefault(season_window(crop, season), {"keys": [], "districts": set()})
        w["keys"].append((crop, season))
        w["districts"].update(names)
    return out


def done_keys():
    if not OUT_CSV.exists():
        return set()
    with OUT_CSV.open(newline="", encoding="utf-8-sig") as fh:
        return {(r["crop"], r["season"]) for r in csv.DictReader(fh)}


def observation_dates(col):
    """[(date, mean CLOUD_COVER, spacecraft)], one per overpass date.

    Same reason as the S2 version: adjacent WRS-2 rows on one overpass are
    separate images, and reduced one by one they become several partial,
    disagreeing district means for the same day.
    """
    got = with_retry(lambda: ee.Dictionary({
        "t": col.aggregate_array("system:time_start"),
        "c": col.aggregate_array("CLOUD_COVER"),
        "s": col.aggregate_array("SPACECRAFT_ID"),
    }).getInfo(), what="landsat observation dates")

    by_date = defaultdict(lambda: ([], set()))
    for t, c, s in zip(got["t"], got["c"], got["s"]):
        d = datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat()
        by_date[d][0].append(float(c))
        by_date[d][1].add(s)
    return [(d, round(sum(c) / len(c), 1), "+".join(sorted(s)))
            for d, (c, s) in sorted(by_date.items())]


def fetch_block(fc, col, dates, scale, tile_scale):
    """{(gaul district, date): values} for a block of dates, in ONE getInfo."""
    imgs = []
    for i, (d, _, _) in enumerate(dates):
        day = col.filterDate(d, ee.Date(d).advance(1, "day"))
        imgs.append(day.mosaic().rename([f"{k}__{i}" for k in landsat.BAND_NAMES]))

    reducer = ee.Reducer.mean().combine(ee.Reducer.count(), None, True)
    raw = with_retry(lambda: ee.Image.cat(imgs).reduceRegions(
        collection=fc, reducer=reducer, scale=scale, tileScale=tile_scale).getInfo(),
        what="landsat temporal stack")

    out = {}
    for f in raw.get("features", []):
        p = f["properties"]
        for i, (d, cloud, craft) in enumerate(dates):
            vals = {}
            for k in landsat.BAND_NAMES:
                v = p.get(f"{k}__{i}_mean")
                vals[k] = None if v is None else round(float(v), 4 if k in landsat.INDICES else 2)
            if all(vals[k] is None for k in landsat.INDICES):
                continue
            vals.update(cloud_pct=cloud, spacecraft=craft,
                        valid_px=int(p.get(f"ndvi__{i}_count") or 0))
            out[(p["ADM2_NAME"], d)] = vals
    return out


def fetch_window(names, start, end):
    """[{district, date, ...}], scale, n_dates -- with the S2 fetch's fallbacks."""
    init()
    fc = district_fc(names)
    to_std = {gaul_lookup()[norm_district(n)]: n for n in names}

    col = landsat.collection(fc, start, end)
    dates = observation_dates(col)
    if not dates:
        raise NoImagery(f"no Landsat scenes under {landsat.MAX_SCENE_CLOUD}% cloud "
                        f"in {start}..{end}")

    for scale in [SCALE_M] + FALLBACK_SCALES:
        for tile in TILE_SCALES:
            for size in DATE_CHUNKS:
                try:
                    merged = {}
                    for i in range(0, len(dates), size):
                        merged.update(fetch_block(fc, col, dates[i:i + size], scale, tile))
                        if size < len(dates):
                            time.sleep(DELAY_SECONDS)
                except Exception as e:                   # noqa: BLE001
                    if not _is_limit(e):
                        raise
                    print(f"      limit hit at {size} dates/request, tileScale={tile}, {scale}m")
                    continue
                rows = [{"district": to_std.get(g, g), "date": d, **v}
                        for (g, d), v in sorted(merged.items())]
                return rows, scale, len(dates)

    raise RuntimeError("still over the limit at the coarsest scale and smallest chunk")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, help="stop after N windows")
    args = ap.parse_args()

    units = plan_units()
    done = done_keys()
    windows = plan_windows({k: v for k, v in units.items() if k not in done})
    print(f"{len(units)} crop-season unit(s), {len(done)} done, "
          f"{len(windows)} distinct window(s) to fetch")
    if args.dry_run:
        for (s, e), w in list(windows.items())[:12]:
            print(f"  {s}..{e}  {len(w['districts']):2d} districts  {w['keys']}")
        return
    if not windows:
        print("nothing to do")
        return

    new = not OUT_CSV.exists()
    with OUT_CSV.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        if new:
            w.writeheader()
        for n, ((start, end), unit) in enumerate(windows.items(), 1):
            if args.limit and n > args.limit:
                print(f"--limit {args.limit} reached")
                break
            t0 = time.time()
            try:
                rows, scale, n_dates = fetch_window(sorted(unit["districts"]), start, end)
            except NoImagery:
                print(f"[{n}/{len(windows)}] {start}..{end}  no imagery")
                continue
            except Exception as e:                       # noqa: BLE001
                print(f"[{n}/{len(windows)}] {start}..{end}  FAIL {type(e).__name__}: {e}")
                continue
            # Written per crop-season, each with only ITS districts, so the
            # join in train_landsat is the same (crop, season, district) key as
            # the S2 temporal file.
            for crop, season in unit["keys"]:
                wanted = set(units[(crop, season)])
                for r in rows:
                    if r["district"] in wanted:
                        w.writerow({"crop": crop, "season": season, "scale_m": scale, **r})
            fh.flush()
            print(f"[{n}/{len(windows)}] {start}..{end}  {len(rows):5d} obs  "
                  f"{n_dates} dates  {scale}m  {unit['keys']}  {time.time() - t0:.0f}s")
            time.sleep(DELAY_SECONDS)


if __name__ == "__main__":
    main()
