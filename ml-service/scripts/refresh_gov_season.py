"""Fill a season the government portal has no PBS yields for yet.

    python -m scripts.refresh_gov_season --season 2025-26 --dry-run
    python -m scripts.refresh_gov_season --season 2026-27
    python -m scripts.refresh_gov_season --season 2026-27 --crops wheat --districts Okara

scripts/seed_gov_portal.py can only load a season once its official yields are
published, because it reads data/training_data_real.csv, whose rows exist only
with a yield. This script fills the gap with what IS available during and just
after a season:

  gov_satellite_indices   the district's median composite over the crop's
                          observation window SO FAR (Earth Engine, same
                          fetch, scale and window as the training set)
  gov_yield_predictions   the production model (app.main.model_path(), the one
                          every portal uses) on that composite plus the
                          district's per-date Sentinel-2 and Landsat series
                          (temporal + Landsat columns, same functions as the
                          training rows), out_of_sample, with lead_days =
                          days left to the expected harvest
  gov_risk_alerts         seed_gov_portal's z-score rule, unchanged

TWO GUARDS, because the model and the alert history were built from
COMPLETE-window composites. A composite over the first weeks of a window is
greener or browner than a full-season one for reasons that have nothing to do
with the crop's health, so:

  * no forecast below --min-forecast-coverage of the window (default 0.6),
    and the coverage is written into model_used so the portal shows it;
  * no risk alert until the window is complete (coverage 1.0): a partial
    composite against full-season history would raise false droughts.

Composites are cached in data/gov_season_composites.csv and series features in
data/gov_season_features.csv, both keyed on the window end actually used, so a
re-run fetches only what has changed. Earth Engine is
the slow part (34 districts x the crops whose window is open).
"""
import argparse
import csv
import json
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import joblib
import numpy as np

from app.crops import DEFAULT_SOWING, DURATION_DAYS, INDEX_FEATURES, season_window
from scripts import seed_gov_portal as seed

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "gov_season_composites.csv"
CACHE_COLS = ["district", "season", "crop_type", *INDEX_FEATURES, "window_start",
              "window_end", "used_end", "coverage", "n_images", "scale", "fetched_on"]
SOURCE = "Sentinel-2 L2A median composite over the crop window to date (Google Earth Engine)"
FEATURE_CACHE = ROOT / "data" / "gov_season_features.csv"
FEATURE_COLS = ["district", "season", "crop_type", "used_end", "features"]
MIN_WINDOW_DAYS = 21          # fewer days than this is not a composite worth storing


# ------------------------------------------------------------------ pure rules
def window_plan(crop, season, today):
    """(start, used_end, coverage) for a crop-season, or None if not started.

    Coverage is the fraction of the observation window that has elapsed; a
    window that ended before today is complete (1.0).
    """
    a, b = (date.fromisoformat(x) for x in season_window(crop, season))
    if today < a + timedelta(days=MIN_WINDOW_DAYS):
        return None
    end = min(b, today)
    return a, end, round((end - a).days / max(1, (b - a).days), 3)


def expected_harvest(crop, season):
    """Conventional sowing date in the season's window year, plus duration."""
    a = date.fromisoformat(season_window(crop, season)[0])
    m, d = DEFAULT_SOWING[crop]
    sow = date(a.year, m, d)
    if sow > a + timedelta(days=60):       # sowing falls before the window opens
        sow = date(a.year - 1, m, d)
    return sow + timedelta(days=DURATION_DAYS[crop])


def lead_days(crop, season, used_end):
    return max(0, min(365, (expected_harvest(crop, season) - used_end).days))


def vector(bundle, crop, idx, extra):
    """The model's input row BY NAME, as app.main.build_vector: a feature the
    source observed nothing for (None) gets the bundle's training median; one
    that was never computed (absent) refuses the row -> None."""
    imp = bundle.get("impute") or {}
    row = []
    for n in bundle["feature_names"]:
        if n in idx:
            v = idx[n]
        elif n.startswith("crop_"):
            v = 1.0 if n == f"crop_{crop}" else 0.0
        elif n in extra:
            v = imp.get(n) if extra[n] is None else extra[n]
        else:
            return None
        if v is None:
            return None
        row.append(float(v))
    return row


def predict_rows(bundle, items):
    """[(meta, indices, crop[, extra])] -> gov_yield_predictions rows, interval
    as app/main.py. `extra` carries the temporal + Landsat columns."""
    trained = {str(c) for c in bundle["trained_crops"]}
    keep, X = [], []
    for meta, idx, crop, *rest in items:
        if crop not in trained or any(idx.get(k) is None for k in INDEX_FEATURES):
            continue
        vec = vector(bundle, crop, idx, rest[0] if rest else {})
        if vec is None:
            continue
        X.append(vec)
        keep.append(meta)
    if not X:
        return []
    votes = np.stack([t.predict(np.array(X)) for t in bundle["model"].estimators_])
    out = []
    for m, mu, lo, hi in zip(keep, votes.mean(0), np.percentile(votes, 10, 0),
                             np.percentile(votes, 90, 0)):
        out.append({**m, "predicted_yield": round(float(mu), 2),
                    "ci_low": round(float(lo), 2), "ci_high": round(float(hi), 2)})
    return out


def history_ndvi(target, training_rows, cached_rows):
    """(district, crop) -> [(season, ndvi)] for every season BEFORE `target`,
    from the training file plus completed cached seasons."""
    y = seed.season_years(target)[0]
    out = defaultdict(list)
    for r in training_rows:
        if r.get("ndvi") and seed.season_years(r["season"])[0] < y:
            out[(r["district"], r["crop_type"])].append((r["season"], float(r["ndvi"])))
    have = {(d, c, s) for (d, c), v in out.items() for s, _ in v}
    for r in cached_rows:
        if (r["ndvi"] and float(r["coverage"]) >= 1.0
                and seed.season_years(r["season"])[0] < y
                and (r["district"], r["crop_type"], r["season"]) not in have):
            out[(r["district"], r["crop_type"])].append((r["season"], float(r["ndvi"])))
    return out


# ------------------------------------------------------------------ cache + fetch
def read_cache():
    if not CACHE.exists():
        return []
    with CACHE.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_cache(rows):
    with CACHE.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CACHE_COLS)
        w.writeheader()
        w.writerows(rows)


def read_features():
    if not FEATURE_CACHE.exists():
        return {}
    with FEATURE_CACHE.open(newline="", encoding="utf-8") as fh:
        return {(r["district"], r["season"], r["crop_type"], r["used_end"]):
                json.loads(r["features"]) for r in csv.DictReader(fh)}


def write_features(feats):
    with FEATURE_CACHE.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FEATURE_COLS)
        w.writeheader()
        for (d, s, c, e), f in sorted(feats.items()):
            w.writerow({"district": d, "season": s, "crop_type": c, "used_end": e,
                        "features": json.dumps(f)})


def series_features(bundle, names, crop, season, start, end):
    """{district: {temporal + Landsat columns}} over start..end, for one crop.

    One Earth Engine request per source for every district at once, with the
    training fetchers (500 m district reductions), then the same feature
    functions the training rows were built with: app.temporal over the FULL
    season window (segments are fractions of it), app.landsat_features with
    the bundle's own LST baseline.
    """
    from app import landsat_features as lf
    from app.temporal import temporal_features
    from scripts.build_temporal_features import MIN_VALID_PX
    from scripts.fetch_landsat_observations import fetch_window
    from scripts.fetch_temporal_observations import fetch_unit

    w0, w1 = (date.fromisoformat(x) for x in season_window(crop, season))
    stop = min(w1, end + timedelta(days=1)).isoformat()      # filterDate end is exclusive
    s2, _, _ = fetch_unit(names, start.isoformat(), stop)
    try:
        ls, _, _ = fetch_window(names, start.isoformat(), stop)
    except Exception as e:                                   # noqa: BLE001 - none is an observation
        print(f"    landsat: {e}; Landsat columns get training medians")
        ls = []
    min_px = (bundle.get("landsat") or {}).get("district_min_px", MIN_VALID_PX)
    out = {}
    for d in names:
        s2_d = [r for r in s2 if r["district"] == d]
        obs = sorted(({"date": date.fromisoformat(r["date"][:10]), "cloud_pct": r.get("cloud_pct"),
                       "valid_px": int(r.get("valid_px") or 0),
                       **{k: r.get(k) for k in INDEX_FEATURES}}
                      for r in s2_d if int(r.get("valid_px") or 0) >= MIN_VALID_PX),
                     key=lambda o: o["date"])
        f = temporal_features(obs, w0, w1)
        f.update(lf.with_anomaly(
            lf.window_features([r for r in ls if r["district"] == d], s2_d, w0.isoformat(),
                               w1.isoformat(), ls_min_px=min_px, s2_min_px=MIN_VALID_PX),
            d, crop, bundle.get("lst_baseline")))
        out[d] = f
    return out


def fetch(district, crop, start, end):
    from app.gee import get_district_geometry
    from scripts.build_training_dataset import fetch_with_backoff

    idx, scale = fetch_with_backoff(get_district_geometry(district),
                                    start.isoformat(), (end + timedelta(days=1)).isoformat())
    return idx, scale


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", required=True, help="e.g. 2026-27")
    ap.add_argument("--crops", help="comma list; default every crop the model knows")
    ap.add_argument("--districts", help="comma list; default every gov district")
    ap.add_argument("--min-forecast-coverage", type=float, default=0.6)
    ap.add_argument("--dry-run", action="store_true", help="fetch and compute, write nothing")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    a = ap.parse_args()
    seed.require_env()
    today = date.fromisoformat(a.today) if a.today else date.today()

    districts = {d["name"]: d["id"] for d in seed.select("gov_districts")}
    crops = {c["name"]: c["id"] for c in seed.select("gov_crops")}
    seasons = {s["label"]: s["id"] for s in seed.select("gov_seasons")}
    if a.season not in seasons:
        raise SystemExit(f"season {a.season} is not in gov_seasons. Apply "
                         "supabase/migrations/20261207120000_gov_seasons_2025_2027.sql first.")
    bundle = joblib.load(seed.MODEL)
    want_crops = (a.crops.split(",") if a.crops
                  else [c for c in map(str, bundle["trained_crops"]) if c in crops])
    want_districts = a.districts.split(",") if a.districts else sorted(districts)

    cache = read_cache()
    by_key = {(r["district"], r["season"], r["crop_type"]): r for r in cache}
    plan, skipped = [], defaultdict(int)
    for crop in want_crops:
        w = window_plan(crop, a.season, today)
        if not w:
            skipped[f"{crop}: window not open long enough yet"] += len(want_districts)
            continue
        plan += [(d, crop, *w) for d in want_districts]
    print(f"{a.season}: {len(plan)} district-crop composites planned "
          f"({len({p[1] for p in plan})} crops x {len(want_districts)} districts)")

    fetched = reused = 0
    for i, (dist, crop, start, end, cov) in enumerate(plan, 1):
        hit = by_key.get((dist, a.season, crop))
        if hit and hit["used_end"] == end.isoformat():
            reused += 1
            continue
        try:
            idx, scale = fetch(dist, crop, start, end)
        except Exception as e:                       # noqa: BLE001 - one gap, not a stop
            skipped[f"no imagery / fetch failed ({type(e).__name__})"] += 1
            print(f"  [{i}/{len(plan)}] {dist} {crop}: {e}")
            continue
        row = {"district": dist, "season": a.season, "crop_type": crop,
               **{k: idx.get(k) for k in INDEX_FEATURES},
               "window_start": start.isoformat(), "window_end": season_window(crop, a.season)[1],
               "used_end": end.isoformat(), "coverage": cov,
               "n_images": idx.get("n_images"), "scale": scale,
               "fetched_on": today.isoformat()}
        by_key[(dist, a.season, crop)] = row
        fetched += 1
        if fetched % 10 == 0:
            write_cache(list(by_key.values()))      # resumable
        print(f"  [{i}/{len(plan)}] {dist} {crop}: ndvi {row['ndvi']} ({cov:.0%} of window)")
    write_cache(list(by_key.values()))
    print(f"fetched {fetched}, reused {reused} from {CACHE.name}")

    # Temporal + Landsat columns, for a model that reads them. Per crop, every
    # district in one request per source; only for windows far enough along to
    # be forecast, and only where the cache lacks this window end.
    feats = read_features()
    if "temporal" in bundle:
        by_crop = defaultdict(list)
        for dist, crop, start, end, cov in plan:
            if cov >= a.min_forecast_coverage:
                by_crop[(crop, start, end)].append(dist)
        for (crop, start, end), names in sorted(by_crop.items()):
            todo = [d for d in names if (d, a.season, crop, end.isoformat()) not in feats]
            if not todo:
                continue
            try:
                got = series_features(bundle, todo, crop, a.season, start, end)
            except Exception as e:                   # noqa: BLE001 - one gap, not a stop
                skipped[f"series fetch failed ({type(e).__name__})"] += len(todo)
                print(f"  {crop} series: {e}")
                continue
            feats.update({(d, a.season, crop, end.isoformat()): f for d, f in got.items()})
            write_features(feats)
            print(f"  {crop}: temporal + Landsat features for {len(got)} district(s)")

    rows = [r for r in by_key.values() if r["season"] == a.season
            and r["district"] in districts and r["crop_type"] in crops]
    idx_rows, items = [], []
    for r in rows:
        idx = {k: (float(r[k]) if r[k] not in ("", None) else None) for k in INDEX_FEATURES}
        ids = {"district_id": districts[r["district"]], "crop_id": crops[r["crop_type"]],
               "season_id": seasons[a.season]}
        idx_rows.append({**ids, "date": r["used_end"], **idx,
                         "source": f"{SOURCE}, {r['window_start']} to {r['used_end']}"})
        cov = float(r["coverage"])
        if cov < a.min_forecast_coverage:
            skipped["forecast held back: window coverage below threshold"] += 1
            continue
        used_end = date.fromisoformat(r["used_end"])
        tag = "" if cov >= 1.0 else f" (in-season, {cov:.0%} of window)"
        extra = feats.get((r["district"], a.season, r["crop_type"], r["used_end"]), {})
        items.append(({**ids, "model_used": bundle["model_name"] + tag,
                       "lead_days": lead_days(r["crop_type"], a.season, used_end),
                       "evaluation": "out_of_sample"}, idx, r["crop_type"], extra))
    pred_rows = predict_rows(bundle, items)
    if len(pred_rows) < len(items):
        skipped["forecast refused: model features unavailable"] += len(items) - len(pred_rows)

    training = list(csv.DictReader(open(seed.TRAINING, encoding="utf-8-sig")))
    hist = history_ndvi(a.season, training, list(by_key.values()))
    complete = {(r["district"], r["crop_type"]): float(r["ndvi"]) for r in rows
                if r["ndvi"] not in ("", None) and float(r["coverage"]) >= 1.0}
    series = {k: hist.get(k, []) + [(a.season, v)] for k, v in complete.items()}
    alert_rows = seed.build_alerts(series, a.season, districts, crops, seasons, source=SOURCE)
    held = len(rows) - len(complete)
    if held:
        skipped["risk check held back until the window is complete"] += held

    print("\nbuilt:")
    print(f"  satellite composites  {len(idx_rows)}")
    print(f"  forecasts             {len(pred_rows)}")
    print(f"  risk alerts           {len(alert_rows)}")
    for k, v in sorted(skipped.items()):
        print(f"  skipped: {k:55} {v}")

    print("\nwould write:" if a.dry_run else "\nwriting:")
    seed.upsert("gov_satellite_indices", idx_rows, "district_id,crop_id,season_id,date", a.dry_run)
    seed.upsert("gov_yield_predictions", pred_rows,
                "district_id,crop_id,season_id,lead_days", a.dry_run)
    if a.dry_run:
        print(f"  {'gov_risk_alerts':32} {len(alert_rows):5} rows (dry run, not written)")
    else:
        # Same replace-per-season as the seed script, and only for crops whose
        # window is complete, so a re-run never deletes an alert it cannot rebuild.
        sid = seasons[a.season]
        for cid in sorted({r["crop_id"] for r in alert_rows} |
                          {crops[c] for _, c in complete}):
            seed._req("DELETE", f"gov_risk_alerts?season_id=eq.{sid}&crop_id=eq.{cid}"
                                f"&alert_type=in.%28drought,water_stress%29")
        if alert_rows:
            seed._req("POST", "gov_risk_alerts", alert_rows, prefer="return=minimal")
        print(f"  {'gov_risk_alerts':32} {len(alert_rows):5} rows replaced for {a.season}")
    print("\nDone." + (" (dry run, nothing written)" if a.dry_run else ""))


if __name__ == "__main__":
    main()
