"""Step 11b: turn the per-date observations into one temporal feature row per
district-crop-season.

    python -m scripts.build_temporal_features
    python -m scripts.build_temporal_features --report-only

EXPERIMENTAL. Reads data/temporal_observations_raw.csv and, READ-ONLY,
data/training_data_real.csv for the yield labels. Writes
data/training_data_temporal_experiment.csv. Nothing the production pipeline
uses is written.

ROW COUNT IS PRESERVED. One row per district x crop x season, exactly as
before -- the yield label is never duplicated across segments. What changes is
the width of the row, not the number of rows.

ANTI-LEAKAGE. Every feature for a row is computed from observations carrying
that row's own (crop, season, district) key and falling inside that crop's
own observation window. The yield column is read only to be copied through;
it is never an input to any feature. No harvest date is used, because none is
known for these district-level rows.

MISSING IS MISSING. A segment with no usable observation gets an empty cell
and its *_n count records why. Filling it with the season mean would let the
forest read a fabricated value as an observation, and would quietly hide
exactly the coverage problem this experiment is meant to measure.
"""
import argparse
import csv
from collections import defaultdict
from datetime import date
from pathlib import Path

from app.crops import INDEX_FEATURES, season_window
# The feature code itself lives in app/temporal.py so /predict runs the same
# function on a farm's series; re-imported here under the old names.
from app.temporal import (  # noqa: F401
    MIN_SLOPE_OBS, N_FINE, SEGMENTS, _mean, _median, _round, _slope,
    feature_columns, segment_of, temporal_features,
)

DATA = Path(__file__).resolve().parents[1] / "data"
# Every artifact this experiment produces lives OUTSIDE the ml-service tree,
# in experimental/temporal_features/. The experimental model sat in app/ for
# one run and that is one run too many: app/model.pkl is loaded by path, so a
# rename or a tab-completion slip is all that stands between a research
# artifact and the production predictor. Separate directories remove the
# possibility rather than relying on the filename.
EXPERIMENT = Path(__file__).resolve().parents[2] / "experimental" / "temporal_features"
RAW_CSV = EXPERIMENT / "temporal_observations_raw.csv"
LABELS_CSV = DATA / "training_data_real.csv"          # read-only
OUT_CSV = EXPERIMENT / "training_data_temporal_experiment.csv"

# Below this the district mean is a handful of pixels and mostly edge effect.
MIN_VALID_PX = 20


def _f(v):
    return None if v in (None, "") else float(v)


def load_raw():
    """{(crop, season, district): [row, ...]} ordered by date."""
    if not RAW_CSV.exists():
        raise SystemExit("missing %s -- run scripts.fetch_temporal_observations first"
                         % RAW_CSV)
    by_key = defaultdict(list)
    with RAW_CSV.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            if int(r["valid_px"] or 0) < MIN_VALID_PX:
                continue
            by_key[(r["crop"], r["season"], r["district"])].append({
                "date": date.fromisoformat(r["date"]),
                "cloud_pct": _f(r.get("cloud_pct")),
                "valid_px": int(r["valid_px"] or 0),
                **{k: _f(r.get(k)) for k in INDEX_FEATURES},
            })
    for v in by_key.values():
        v.sort(key=lambda x: x["date"])
    return by_key


def load_labels():
    """[{district, season, crop, yield, plus the five median-composite features}].

    The production features are carried through unchanged so the comparison in
    section 13 can be run on identical rows.
    """
    with LABELS_CSV.open(newline="", encoding="utf-8-sig") as fh:
        return [{
            "district": r["district"], "season": r["season"], "crop": r["crop_type"],
            "actual_yield": float(r["actual_yield"]),
            "median": {k: _f(r.get(k)) for k in INDEX_FEATURES},
        } for r in csv.DictReader(fh)]


META = ["district", "crop", "season", "actual_yield", "obs_start", "obs_end"]
# The production features, carried through under their own names so one file
# can serve both arms of the comparison.
PROD = ["prod_%s" % k for k in INDEX_FEATURES]


def build():
    raw = load_raw()
    labels = load_labels()
    cols = feature_columns()
    rows, missing = [], 0

    for lab in labels:
        key = (lab["crop"], lab["season"], lab["district"])
        obs = raw.get(key, [])
        if not obs:
            missing += 1
        s, e = season_window(lab["crop"], lab["season"])
        start, end = date.fromisoformat(s), date.fromisoformat(e)
        row = {
            "district": lab["district"], "crop": lab["crop"], "season": lab["season"],
            "actual_yield": lab["actual_yield"], "obs_start": s, "obs_end": e,
        }
        for k in INDEX_FEATURES:
            row["prod_%s" % k] = lab["median"][k]
        row.update(temporal_features(obs, start, end))
        rows.append(row)

    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with OUT_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=META + PROD + cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in META + PROD + cols})

    print("wrote %d row(s) x %d column(s) -> %s"
          % (len(rows), len(META + PROD + cols), OUT_CSV))
    print("label rows with no temporal observation at all: %d" % missing)
    return rows, cols


# ------------------------------------------------------------------ reports
def report_missing(rows, cols):
    print("\n=== missing-data statistics ===")
    feat = [c for c in cols if not c.endswith("_count") and c != "segments_covered"]
    n = len(rows)
    print("  rows: %d   engineered columns: %d" % (n, len(cols)))
    blank = {c: sum(1 for r in rows if r.get(c) is None) for c in feat}
    worst = sorted(blank.items(), key=lambda kv: -kv[1])
    print("  columns fully populated: %d of %d"
          % (sum(1 for c in feat if blank[c] == 0), len(feat)))
    print("  most-missing columns:")
    for c, m in worst[:8]:
        print("    %-28s %5d (%4.1f%%)" % (c, m, 100 * m / n))

    print("  per crop: rows, mean obs/season, %% of rows missing each segment")
    print("    %-10s %5s %8s %7s %7s %7s" % ("crop", "rows", "obs/seas", "early", "mid", "late"))
    for c in sorted(set(r["crop"] for r in rows)):
        g = [r for r in rows if r["crop"] == c]
        line = [100 * sum(1 for r in g if r["%s_observation_count" % s] == 0) / len(g)
                for s in SEGMENTS]
        print("    %-10s %5d %8.1f %6.1f%% %6.1f%% %6.1f%%"
              % (c, len(g), _mean([float(r["valid_observation_count"]) for r in g]),
                 *line))


def report_collision(rows, cols):
    """Section 7: do temporal features separate the wheat/barley pairs?"""
    print("\n=== wheat / barley collision ===")
    prod_sig, temp_sig = defaultdict(list), defaultdict(list)
    feat = [c for c in cols if c.endswith(("_mean", "_peak", "_min", "_amplitude",
                                           "_change", "_frac", "_slope", "_median",
                                           "_to_mid", "_to_late"))]
    wb = [r for r in rows if r["crop"] in ("wheat", "barley")]
    for r in wb:
        prod_sig[tuple(r["prod_%s" % k] for k in INDEX_FEATURES)].append(r)
        temp_sig[tuple(r.get(c) for c in feat)].append(r)

    def cross(sig):
        pairs = 0
        for g in sig.values():
            crops = set(r["crop"] for r in g)
            if len(crops) > 1:
                pairs += sum(1 for r in g if r["crop"] == "barley")
        return pairs

    # A row with no usable observation has an all-empty temporal vector, and
    # every such row matches every other one. Counting those as "still
    # colliding" would blame the representation for a coverage gap, so they
    # are reported on their own line instead.
    seen = [r for r in wb if r["valid_observation_count"]]
    old, new = cross(prod_sig), cross(temp_sig)
    blank = len(wb) - len(seen)
    old_seen = cross({k: v for k, v in prod_sig.items()
                      if all(r["valid_observation_count"] for r in v)})
    new_seen = cross({k: v for k, v in temp_sig.items()
                      if all(r["valid_observation_count"] for r in v)})
    print("  wheat+barley rows examined            : %d" % len(wb))
    print("  of those with no usable observation   : %d" % blank)
    print("  identical under 5 median features     : %d  (observed rows only: %d)"
          % (old, old_seen))
    print("  identical under temporal features     : %d  (observed rows only: %d)"
          % (new, new_seen))
    print("  became distinguishable (observed)     : %d" % (old_seen - new_seen))

    # Do the temporal vectors carry real variation, or are they constant?
    both = [r for r in wb if r["ndvi_early_mean"] is not None]
    for c in ("wheat", "barley"):
        g = [r for r in both if r["crop"] == c]
        if not g:
            continue
        print("  %s: n=%d  ndvi early/mid/late means  %s"
              % (c, len(g), "  ".join(
                  "%s=%s" % (s, _fmt(_mean([r["ndvi_%s_mean" % s] for r in g])))
                  for s in SEGMENTS)))


def report_anomaly(rows):
    """Section 8: what do the onion and sugarcane curves actually look like?"""
    print("\n=== onion / sugarcane data quality ===")
    for c in ("onion", "sugarcane", "wheat"):          # wheat as a reference curve
        g = [r for r in rows if r["crop"] == c]
        if not g:
            continue
        print("  %s  (n=%d, %s)" % (c, len(g), "reference" if c == "wheat" else "under review"))
        print("     mean NDVI by fifth of window : %s"
              % "  ".join(_fmt(_mean([r["ndvi_q%d_mean" % i] for r in g]))
                          for i in range(1, N_FINE + 1)))
        print("     mean obs/season %.1f   mean max gap %.0f d   mean cloud %s%%   "
              "mean valid px %s"
              % (_mean([float(r["valid_observation_count"]) for r in g]),
                 _mean([float(r["max_gap_days"]) for r in g]),
                 _fmt(_mean([r["cloud_pct_mean"] for r in g]), 1),
                 _fmt(_mean([r["valid_px_mean"] for r in g]), 0)))
        peaks = [r["ndvi_peak"] for r in g if r["ndvi_peak"] is not None]
        amps = [r["ndvi_amplitude"] for r in g if r["ndvi_amplitude"] is not None]
        pf = [r["ndvi_peak_frac"] for r in g if r["ndvi_peak_frac"] is not None]
        print("     NDVI peak %s   amplitude %s   peak position %s of window"
              % (_fmt(_mean(peaks)), _fmt(_mean(amps)), _fmt(_mean(pf), 2)))
        have = [r for r in g if r["ndvi_peak"] is not None]
        odd = [r for r in have if r["ndvi_peak"] < 0.25]
        print("     rows whose NDVI never exceeds 0.25: %d of %d observed (%s)"
              % (len(odd), len(have),
                 "%.1f%%" % (100 * len(odd) / len(have)) if have else "n/a"))
        # Does the anomaly survive the temporal split, or was it the composite?
        for col in ("prod_ndvi", "ndvi_season_median", "ndvi_peak", "ndvi_amplitude"):
            print("     corr(%-20s, yield) = %s" % (col, _fmt(_pearson(
                [r.get(col) for r in g], [r["actual_yield"] for r in g]), 3)))


def _pearson(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 3:
        return None
    n = len(pairs)
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    num = sum((x - mx) * (y - my) for x, y in pairs)
    dx = sum((x - mx) ** 2 for x, _ in pairs) ** 0.5
    dy = sum((y - my) ** 2 for _, y in pairs) ** 0.5
    return num / (dx * dy) if dx and dy else None


def _fmt(v, places=3):
    return "n/a" if v is None else ("%.*f" % (places, v))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report-only", action="store_true",
                    help="re-read the experimental CSV and reprint the reports")
    args = ap.parse_args()

    if args.report_only:
        with OUT_CSV.open(newline="", encoding="utf-8-sig") as fh:
            rows = [{k: (None if v == "" else _maybe(v)) for k, v in r.items()}
                    for r in csv.DictReader(fh)]
        cols = feature_columns()
    else:
        rows, cols = build()

    report_missing(rows, cols)
    report_collision(rows, cols)
    report_anomaly(rows)


def _maybe(v):
    try:
        return float(v)
    except ValueError:
        return v


if __name__ == "__main__":
    main()
