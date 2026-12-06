"""Re-extract the training features with the field-boundary crop mask.

    python -m scripts.build_masked_training_dataset --dry-run
    python -m scripts.build_masked_training_dataset --limit 2 --out /tmp/x.csv
    python -m scripts.build_masked_training_dataset           # ~2378 rows, ~6-7 h

Writes data/training_data_masked_v1.csv. Never touches training_data_real.csv,
model.pkl or the database.

WHY. A model trained on unmasked district composites and served masked field
pixels sees two different distributions under the same column names. This
builds the masked counterpart of every training row through
app.fieldmask.masked_composite, which runs the SAME static mask (land cover,
seasonal persistence, edge) and the SAME _stats() reducer as the per-field
inference path. Every row carries feature_geometry = "polygon:<version>", so a
masked training set cannot be mixed with the unmasked one or with a later
masking version.

Same rows (taken from training_data_real.csv), same windows (season_window),
same 100 m composite scale and coarsening fallback as build_training_dataset.
Resumable on (district, season, crop_type).
"""
import argparse
import csv
import time
from pathlib import Path

from app import fieldmask as fm
from app.crops import INDEX_FEATURES, season_window
from app.gee import DistrictNotFound, NoImagery, get_district_geometry
from scripts.build_training_dataset import DISTRICT_SCALE, FALLBACK_SCALES

DATA = Path(__file__).resolve().parents[1] / "data"
LABELS = DATA / "training_data_real.csv"
OUT_CSV = DATA / f"training_data_masked_{fm.MASKING_VERSION.split('-')[-1]}.csv"

FIELDNAMES = (["district", "season", "crop_type", *INDEX_FEATURES, "actual_yield",
               "yield_confidence", "valid_px", *fm.PX_FEATURES, *fm.META_COLUMNS,
               "edge_fallback", "landcover_source", "scale_m"])


def done(path):
    if not path.exists():
        return set()
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return {(r["district"], r["season"], r["crop_type"]) for r in csv.DictReader(fh)}


def fetch(geom, start, end):
    """masked_composite with build_training_dataset's coarsening on memory limits."""
    for scale in [DISTRICT_SCALE, *FALLBACK_SCALES]:
        try:
            return (*fm.masked_composite(geom, start, end, scale), scale)
        except NoImagery:
            raise
        except Exception as e:                       # noqa: BLE001
            if "memory" not in str(e).lower():
                raise
            print(f"      memory limit at {scale} m; coarsening")
    raise RuntimeError("memory limit at every scale")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", type=Path, default=OUT_CSV)
    args = ap.parse_args()

    with LABELS.open(newline="", encoding="utf-8-sig") as fh:
        labels = list(csv.DictReader(fh))
    have = done(args.out)
    todo = [r for r in labels if (r["district"], r["season"], r["crop_type"]) not in have]
    print(f"{len(labels)} training rows, {len(have)} done, {len(todo)} to extract "
          f"with {fm.POLYGON_MARKER}")
    if args.dry_run or not todo:
        return

    new = not args.out.exists()
    with args.out.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        if new:
            w.writeheader()
        for n, r in enumerate(todo, 1):
            if args.limit and n > args.limit:
                print(f"--limit {args.limit} reached")
                break
            t0 = time.time()
            try:
                vals, meta, scale = fetch(get_district_geometry(r["district"]),
                                          *season_window(r["crop_type"], r["season"]))
            except (DistrictNotFound, NoImagery) as e:
                print(f"  SKIP {r['district']} {r['crop_type']} {r['season']}: {e}")
                continue
            except Exception as e:                   # noqa: BLE001
                print(f"  FAIL {r['district']} {r['crop_type']} {r['season']}: "
                      f"{type(e).__name__}: {e}")
                continue
            w.writerow({**{k: r[k] for k in ("district", "season", "crop_type",
                                             "actual_yield", "yield_confidence")},
                        **{k: vals.get(k) for k in (*INDEX_FEATURES, "valid_px",
                                                    *fm.PX_FEATURES, *fm.META_COLUMNS)},
                        "edge_fallback": meta["edge_fallback"],
                        "landcover_source": meta["landcover_source"], "scale_m": scale})
            fh.flush()
            print(f"[{n}/{len(todo)}] {r['district']:16s} {r['crop_type']:9s} {r['season']}  "
                  f"ndvi {vals['ndvi']}  kept {meta['valid_pixel_fraction']:.0%}  "
                  f"{time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
