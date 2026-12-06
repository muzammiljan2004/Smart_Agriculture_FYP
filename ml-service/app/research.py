"""Researcher portal — training and evaluation executor.

THE PORTAL IS THE CONTROL SURFACE; THIS IS WHERE THE WORK HAPPENS. Nothing in
`frontend/src/research` fits a model. The portal inserts a `model_runs` row and
POSTs its id here; this module reads the row, does the work, and writes the
metrics back.

WHERE AUTHORISATION LIVES, and why it is not re-checked here.

The insert policies on `model_runs` are the permission gate: a researcher
without `can_run_models` cannot create an evaluation row, and one without
`can_train_models` cannot create a training row -- Postgres refuses, even for a
request crafted straight at PostgREST. So a queued row that exists is a row
somebody was allowed to create, and this module's job is to execute it, not to
second-guess who asked. What it DOES verify is that the row is still `queued`,
which is what stops the same job being run twice.

THE ASYNC MECHANISM IS A DAEMON THREAD, matching `app/gee.py`. The project has
no queue, no broker and no realtime subscription, and adding one for this would
be new infrastructure. So a request returns as soon as the job is accepted, the
work proceeds on a daemon thread, and the portal POLLS `job_status` plus
`model_run_logs` -- the same useQuery/reload path every other screen uses.

Consequence, stated plainly: a job dies if the service restarts mid-run. It is
left `running` forever rather than being retried, because a half-trained model
silently resuming is worse than one that visibly never finished. `reap_stale()`
marks those failed on the next startup.
"""
from __future__ import annotations

import csv
import io
import re
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np

from app.db import db

# Uploaded datasets land beside the committed ones rather than in a Supabase
# Storage bucket -- no bucket is configured in this project, and the ML service
# already reads its training data from this directory.
DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "research"
MODEL_DIR = Path(__file__).resolve().parent / "models" / "research"

# Trained artefacts. *.pkl is already gitignored, which is what we want: a
# 70 MB forest per training run has no business in the repository.
MODEL_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)

INDEX_COLUMNS = ("ndvi", "evi", "ndwi", "savi", "nbr")
TARGET_COLUMN = "actual_yield"
TEMPORAL_COLUMNS = ("date", "season")  # at least one required

# COLUMN ALIASES, so this project's own files upload without being renamed.
#
# experimental/temporal_features/training_data_temporal_experiment.csv names its
# season-median composites `prod_ndvi` ... `prod_nbr` and its crop column `crop`.
# That is the same representation the production model trains on, under
# different headings -- and rejecting it for the headings would mean the
# researcher portal cannot read the project's own experimental dataset.
#
# First match wins, and a canonical column always beats its alias: a file
# carrying both `ndvi` and `prod_ndvi` uses `ndvi`.
COLUMN_ALIASES = {
    "ndvi": ("prod_ndvi",),
    "evi": ("prod_evi",),
    "ndwi": ("prod_ndwi",),
    "savi": ("prod_savi",),
    "nbr": ("prod_nbr",),
    "crop_type": ("crop",),
}

# WHAT IS DELIBERATELY *NOT* PICKED UP from that file.
#
# It carries ~90 further engineered columns -- q1-q5 level means, growth and
# decline slopes, peak timing, and a coverage/quality block. They are not used,
# and auto-including every numeric column would be actively harmful: the
# coverage block contains `valid_px_mean`, which docs/step11_temporal_experiment.md
# §4 records as a DISTRICT-IDENTITY PROXY that inflated holdout R2 from 0.9311
# to 0.9465 until it was ablated out. Hoovering up unknown numeric columns would
# silently re-introduce exactly the leak this project found and removed.
#
# TODO(temporal): to train on the temporal block properly, add an explicit
# opt-in feature-group selector on screen 7 listing the groups by name, so a
# researcher chooses `veg_only` or `temporal` knowingly -- the arms the
# experiment actually compared.

# Optional blocks. Present -> used as features; absent -> the model trains on
# indices alone, which is what the production model already does.
WEATHER_COLUMNS = ("tmax_mean_c", "tmin_mean_c", "tmax_peak_c", "rain_mm")
SOIL_COLUMNS = ("ph", "clay_pct", "silt_pct", "sand_pct", "bulk_dens", "water_33k")

# The model types this service trains: exactly what the portal offers
# (frontend/src/research/lib/access.js; research-selfcheck.mjs checks they
# match). A run row naming anything else -- the schema CHECK still admits
# 'CNN' -- fails with a reason rather than a traceback.
TRAINABLE = {"RandomForest", "XGBoost", "LSTM"}

# THE SEQUENCE AN LSTM READS: the season cut into five consecutive stages, the
# mean of each index per stage. These are the `{index}_q{k}_mean` columns of
# experimental/temporal_features/training_data_temporal_experiment.csv. A flat
# file has no time axis, and an LSTM over a single step is just a slower
# dense network, so LSTM training refuses a file without them.
SEQUENCE_STEPS = 5
SEQUENCE_COLUMNS = tuple(f"{c}_q{k}_mean"
                         for k in range(1, SEQUENCE_STEPS + 1) for c in INDEX_COLUMNS)


class DatasetInvalid(Exception):
    """The uploaded file is not a usable temporal dataset."""


# ------------------------------------------------------------------- scoping
#
# The portal lets a run be narrowed to one crop, district or season. Those come
# in as foreign keys on the run row, while the dataset is a flat CSV holding
# plain labels -- so the key has to be resolved to its label and matched against
# a column. The run row recording a crop_id while the fit used every crop is the
# worst of the available outcomes: two runs scoped to different crops return
# byte-identical metrics and the screen presents them as a per-crop comparison.
#
#   run column   -> (csv column, lookup table,   label column)
SCOPE_COLUMNS = {
    "crop_id": ("crop_type", "gov_crops", "name"),
    "district_id": ("district", "gov_districts", "name"),
    "season_id": ("season", "gov_seasons", "label"),
}


def _scope_of(run: dict) -> dict[str, str]:
    """Resolve the run's scope keys to lowercase labels, keyed by CSV column."""
    want: dict[str, str] = {}
    for key, (col, table, label) in SCOPE_COLUMNS.items():
        rid = run.get(key)
        if not rid:
            continue
        row = (db().table(table).select(label).eq("id", rid)
               .limit(1).execute().data or [None])[0]
        if not row:
            raise DatasetInvalid(
                f"The run is scoped to a {table[4:-1]} that no longer exists."
            )
        want[col] = str(row[label]).strip().lower()
    return want


def _resolve(cols: set[str]) -> dict[str, str]:
    """Map each canonical column name to the actual header present in the file.

    Returns only the ones that ARE present, so callers test membership on the
    canonical name and read through the mapping.
    """
    found = {}
    # The scope entries contribute their CSV column name (`district`), not the
    # run's key name (`district_id`) -- the file knows nothing about the keys.
    scope_cols = [col for col, _, _ in SCOPE_COLUMNS.values()]
    for canon in (list(INDEX_COLUMNS)
                  + [TARGET_COLUMN, "crop_type", *scope_cols, *TEMPORAL_COLUMNS]):
        if canon in cols:
            found[canon] = canon
            continue
        for alias in COLUMN_ALIASES.get(canon, ()):
            if alias in cols:
                found[canon] = alias
                break
    return found


# --------------------------------------------------------------- validation

def validate_csv(text: str) -> tuple[int, list[str]]:
    """Check an uploaded dataset against the expected temporal schema.

    Returns (record_count, notes). Raises DatasetInvalid with a message meant
    to be shown to the researcher -- the brief asks for "a clear UI error,
    never a silent failure or crash", so every rejection below names the
    column that is missing rather than saying "invalid".
    """
    if not text.strip():
        raise DatasetInvalid("The file is empty.")

    try:
        reader = csv.DictReader(io.StringIO(text))
        header = reader.fieldnames or []
    except csv.Error as e:
        raise DatasetInvalid(f"Could not parse as CSV: {e}") from e

    if not header:
        raise DatasetInvalid("The file has no header row.")

    cols = {h.strip().lower() for h in header}
    at = _resolve(cols)

    missing_idx = [c for c in INDEX_COLUMNS if c not in at]
    if missing_idx:
        alias_hint = ""
        for c in missing_idx:
            aliases = COLUMN_ALIASES.get(c, ())
            if aliases:
                alias_hint = (" Accepted alternative headings: "
                              + ", ".join(f"`{a}`" for a in
                                          sum((COLUMN_ALIASES.get(x, ()) for x in INDEX_COLUMNS), ()))
                              + ".")
                break
        raise DatasetInvalid(
            "Missing vegetation index column(s): " + ", ".join(missing_idx)
            + f". A temporal dataset needs all five of {', '.join(INDEX_COLUMNS)}."
            + alias_hint
        )

    if TARGET_COLUMN not in at:
        raise DatasetInvalid(
            f"Missing the target column `{TARGET_COLUMN}`. Without a label there "
            "is nothing to train against. A file of raw per-date observations "
            "(one row per satellite pass) has no yield to learn from -- the "
            "label lives in the per-season file and the two have to be joined "
            "before upload."
        )

    if not any(c in at for c in TEMPORAL_COLUMNS):
        raise DatasetInvalid(
            "Missing a temporal column: one of "
            + " or ".join(f"`{c}`" for c in TEMPORAL_COLUMNS)
            + " is required so observations can be ordered in time."
        )

    # Count rows that are actually usable. A row with no target teaches the
    # model nothing and a row with an unparseable index is worse than absent,
    # so both are excluded from the count the portal displays.
    usable = 0
    blank_target = 0
    bad_numbers = 0
    for row in reader:
        low = {(k or "").strip().lower(): v for k, v in row.items()}
        tgt = (low.get(at[TARGET_COLUMN]) or "").strip()
        if not tgt:
            blank_target += 1
            continue
        try:
            float(tgt)
            for c in INDEX_COLUMNS:
                v = (low.get(at[c]) or "").strip()
                if v:
                    float(v)
        except ValueError:
            bad_numbers += 1
            continue
        usable += 1

    if usable == 0:
        raise DatasetInvalid(
            "No usable rows: every row either has a blank "
            f"`{TARGET_COLUMN}` ({blank_target}) or a non-numeric value "
            f"({bad_numbers}). Nothing was saved."
        )

    notes = [f"{usable} usable rows"]
    if blank_target:
        notes.append(f"{blank_target} skipped (blank {TARGET_COLUMN})")
    if bad_numbers:
        notes.append(f"{bad_numbers} skipped (non-numeric)")
    present = [b for b, cs in (("weather", WEATHER_COLUMNS), ("soil", SOIL_COLUMNS))
               if any(c in cols for c in cs)]
    if "crop_type" in at:
        present.append("crop one-hot")
    notes.append("optional blocks present: " + (", ".join(present) if present else "none"))
    renamed = [f"{c} <- {at[c]}" for c in at if at[c] != c]
    if renamed:
        notes.append("resolved by alias: " + ", ".join(renamed))
    extra = len(cols) - len(at) - sum(1 for c in (*WEATHER_COLUMNS, *SOIL_COLUMNS) if c in cols)
    if extra > 10:
        notes.append(f"{extra} further columns present and NOT used as features "
                     "(see COLUMN_ALIASES note in app/research.py)")
    return usable, notes


# ------------------------------------------------------------------ logging

def _dataset_path(ds: dict) -> Path:
    """The dataset's file, confined to DATA_DIR.

    storage_path is a database value, so it is checked like user input: an
    absolute path or a ../ escape is refused BEFORE touching the disk, or the
    "missing from disk" error would tell the caller which files exist.
    """
    raw = str(ds["storage_path"])
    root = DATA_DIR.resolve()
    path = (DATA_DIR.parent / raw).resolve()
    if Path(raw).is_absolute() or not path.is_relative_to(root):
        raise DatasetInvalid("The dataset's storage path points outside the research data "
                             "folder and was refused.")
    if not path.exists():
        raise DatasetInvalid(f"Dataset file is missing from disk: {raw}")
    return path


def _log(run_id: str, line: str) -> None:
    """Append one progress line. Never raises: a logging failure must not kill
    a training run that is otherwise fine."""
    try:
        db().table("model_run_logs").insert(
            {"model_run_id": run_id, "log_line": line[:2000]}
        ).execute()
    except Exception:  # noqa: BLE001 - logging is best effort by design
        pass


def _patch(run_id: str, **fields) -> None:
    db().table("model_runs").update(fields).eq("id", run_id).execute()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ----------------------------------------------------------------- features

def _load_matrix(path: Path,
                 scope: dict[str, str] | None = None,
                 sequence: bool = False,
                 with_meta: bool = False,
                 ):
    """Read a dataset CSV into (X, y, feature_names).

    `with_meta=True` adds a fourth item, {"season": [...], "synthetic": [...]}
    per row, which the season splits need. `synthetic` is True where the file's
    `data_source` column says so; files without that column are all real.

    `sequence=True` appends SEQUENCE_COLUMNS (the LSTM's input) and refuses a
    file that lacks them. Off by default, so RandomForest and XGBoost keep
    exactly the feature set they had.

    `scope` is {csv_column: lowercase_label} from `_scope_of`, and rows that do
    not match EVERY entry are dropped before anything is fitted. A scope naming
    a column the file does not carry raises rather than being ignored: a run
    recorded as crop-scoped whose numbers came from all eleven crops is a
    mislabelled result, which is worse than a refusal.

    Indices always; CROP ONE-HOT where the file names a crop; weather and soil
    only where the file carries them. Rows with a blank or unparseable target
    are dropped -- the same rule the validator counted by, so `record_count` on
    screen 3 matches what training actually saw.

    WHY THE CROP ONE-HOT IS NOT OPTIONAL WHEN A crop_type COLUMN EXISTS.
    This dataset pools crops whose yields span roughly 0.8 to 65 t/ha, so crop
    identity carries most of the variance in the target. Training on the five
    indices alone scored R2 0.12 against the production model's 0.92 on the
    SAME file -- not because the indices are weak, but because without knowing
    which crop a row is, the model cannot tell sugarcane from wheat and is
    reduced to predicting a single pooled mean.

    `train_real.py` builds `idx + crop_one_hot + soil + weather` in that order,
    and this now mirrors it, so a model trained here is comparable to the
    shipped one rather than quietly crippled.
    """
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    if not rows:
        raise DatasetInvalid(f"{path.name} has no rows.")

    cols = {(k or "").strip().lower() for k in rows[0]}
    # Alias map, so `prod_ndvi` and `crop` are read as `ndvi` and `crop_type`.
    at = _resolve(cols)
    for c in (*INDEX_COLUMNS, TARGET_COLUMN):
        if c not in at:
            raise DatasetInvalid(f"{path.name} has no `{c}` column, under any accepted heading.")

    # Apply the scope FIRST, so everything downstream -- which crops get a
    # one-hot column, the medians, the split -- is computed on the rows the run
    # actually covers rather than on the whole file.
    for col, label in (scope or {}).items():
        if col not in at:
            raise DatasetInvalid(
                f"This run is scoped to {col.replace('_type', '')} '{label}', but "
                f"{path.name} has no `{col}` column, so the scope cannot be "
                "applied. Upload a file that carries it, or run without the filter."
            )
        # at[] holds the lowercase-stripped name; the file's own spelling is
        # what DictReader keys on, so resolve it once rather than per row.
        hdr = next((k for k in rows[0] if (k or "").strip().lower() == at[col]), None)
        rows = [r for r in rows if (r.get(hdr) or "").strip().lower() == label]
        if not rows:
            raise DatasetInvalid(
                f"No rows in {path.name} have {col} = '{label}'. Nothing to run on."
            )

    # Only the crops this file actually contains get a column. Encoding all
    # eleven when the file holds one would hand the forest ten constant-zero
    # features, and a model trained on a wheat-only file would then demand
    # columns no wheat-only evaluation set could supply.
    crops_present = []
    if "crop_type" in at:
        seen = {(r.get(at["crop_type"]) or "").strip().lower() for r in rows}
        crops_present = sorted(c for c in seen if c)

    feats = list(INDEX_COLUMNS)
    feats += [f"crop_{c}" for c in crops_present]
    feats += [c for c in WEATHER_COLUMNS if c in cols]
    feats += [c for c in SOIL_COLUMNS if c in cols]
    if sequence:
        missing = [c for c in SEQUENCE_COLUMNS if c not in cols]
        if missing:
            raise DatasetInvalid(
                f"LSTM needs the in-season sequence columns ({', '.join(SEQUENCE_COLUMNS[:5])} "
                f"... through q{SEQUENCE_STEPS}); {path.name} is missing {len(missing)} of them. "
                "Upload the temporal experiment dataset "
                "(training_data_temporal_experiment.csv), which carries them.")
        feats += list(SEQUENCE_COLUMNS)

    X: list[list[float]] = []
    y: list[float] = []
    seasons: list[str] = []
    synthetic: list[bool] = []
    for row in rows:
        low = {(k or "").strip().lower(): v for k, v in row.items()}
        tgt = (low.get(at[TARGET_COLUMN]) or "").strip()
        if not tgt:
            continue
        try:
            target = float(tgt)
            # A blank optional cell becomes NaN, not 0. Zero NDVI is a real
            # reading that means bare ground; using it for "unknown" would
            # teach the model that a missing observation looks like a dead
            # field. The imputer below replaces NaN with the training median.
            crop = (low.get(at.get("crop_type", "")) or "").strip().lower()
            vec = []
            for c in feats:
                if c.startswith("crop_"):
                    # A one-hot is never missing: the crop either is or is not
                    # this one. NaN here would be imputed to the column median,
                    # which for a one-hot is a meaningless fraction of a crop.
                    vec.append(1.0 if c == f"crop_{crop}" else 0.0)
                    continue
                # Read through the alias map: `ndvi` may live under `prod_ndvi`.
                v = (low.get(at.get(c, c)) or "").strip()
                vec.append(float(v) if v else float("nan"))
        except ValueError:
            continue
        X.append(vec)
        y.append(target)
        seasons.append((low.get("season") or "").strip())
        synthetic.append((low.get("data_source") or "").strip().lower() == "synthetic")

    if not X:
        raise DatasetInvalid(f"{path.name} has no rows with a usable {TARGET_COLUMN}.")

    Xa = np.asarray(X, dtype=float)
    # Column medians, computed on the whole file here because this matrix is
    # split afterwards. Documented as a simplification: strictly the median
    # should be fitted on the train half alone.
    # ponytail: whole-file median imputation; fit on the train split only if
    # missingness ever rises above a few percent.
    med = np.nanmedian(Xa, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    Xa = np.where(np.isnan(Xa), med, Xa)
    if with_meta:
        return Xa, np.asarray(y, dtype=float), feats, {
            "season": np.asarray(seasons), "synthetic": np.asarray(synthetic, dtype=bool)}
    return Xa, np.asarray(y, dtype=float), feats


# HOW A TRAINING RUN IS SCORED. Season-based by default, because a random row
# split leaves the test rows' own season in training (through other districts
# and crops of the same year), so the model is told that year's conditions --
# something it never has when predicting a season before its yields exist.
#
#   season_holdout  test on HOLDOUT_SEASONS, train on the rest. The same split
#                   as scripts/train_real.py, so the number is comparable to
#                   the production model's.
#   loso            leave-one-season-out: one fit per season, every season
#                   scored by a model that never saw it. The saved model is a
#                   final fit on all rows.
#   random          shuffled rows by train_split. Kept for old runs only.
#
# Synthetic rows (data_source = synthetic) are only ever TRAINED on: they are
# never scored, and those labelled with a test season are dropped from that
# fold's training too, since they may be derived from its real rows.
SPLIT_MODES = ("season_holdout", "loso", "random")
HOLDOUT_SEASONS = ("2021-22", "2022-23")   # = scripts/train_real.TEST_SEASONS


def _folds(mode: str, n: int, meta: dict, ratio: float):
    """[(train_idx, test_idx), ...] plus a one-line description of the split."""
    season, syn = meta["season"], meta["synthetic"]
    real = ~syn
    if mode == "random":
        tr, te = _random_idx(n, ratio)
        te = te[real[te]]
        if len(te) == 0:
            raise DatasetInvalid("The random test half has no real (non-synthetic) rows to score.")
        return [(tr, te)], f"random rows, ratio {ratio}"

    if (season == "").any():
        raise DatasetInvalid(
            "A season split needs a `season` value on every row; this file has rows "
            "without one. Add the column, or choose the random split.")
    if mode == "season_holdout":
        held = np.isin(season, HOLDOUT_SEASONS)
        tr, te = np.where(~held)[0], np.where(held & real)[0]
        if len(te) == 0 or len(tr) == 0:
            raise DatasetInvalid(
                f"Season holdout trains on every season except {', '.join(HOLDOUT_SEASONS)} "
                f"and tests on those; these rows have {len(tr)} to train on and {len(te)} "
                "real rows to test. A run scoped to one season cannot be split by season; "
                "remove the season filter or choose the random split.")
        return [(tr, te)], f"season holdout: test {', '.join(HOLDOUT_SEASONS)}"

    if mode == "loso":
        folds = [(np.where(season != s)[0], np.where((season == s) & real)[0])
                 for s in sorted(set(season))]
        folds = [(tr, te) for tr, te in folds if len(tr) and len(te)]
        if len(folds) < 2:
            raise DatasetInvalid("Leave-one-season-out needs real rows from at least two seasons.")
        return folds, f"leave-one-season-out over {len(folds)} seasons"

    raise DatasetInvalid(f"split_mode must be one of {', '.join(SPLIT_MODES)}, got {mode!r}.")


def _split(X, y, ratio: float, seed: int = 42):
    """Deterministic shuffle split. Seeded so a re-run of the same config on
    the same dataset_version reproduces the same numbers -- which is the whole
    point of pinning a dataset_version in the first place."""
    tr, te = _random_idx(len(y), ratio, seed)
    return X[tr], X[te], y[tr], y[te]


def _random_idx(n: int, ratio: float, seed: int = 42):
    order = np.random.default_rng(seed).permutation(n)
    cut = max(1, int(round(n * ratio)))
    tr, te = order[:cut], order[cut:]
    if len(te) == 0:  # tiny dataset: keep one row back rather than scoring on train
        tr, te = order[:-1], order[-1:]
    return tr, te


# ------------------------------------------------------------------ metrics

def _report(y_true, y_pred, *, feats, n_train, n_test, started, scope=None) -> dict:
    """The numbers the screen shows that are NOT model_runs columns.

    MSE, the residual summary, the split sizes and the feature list all belong
    to a run but do not each deserve a column -- they are written once, read as
    a block, and never filtered or sorted on. So they ride in
    run_config.report, which needs no migration and keeps the table's columns
    to the ones screens actually query.

    MSE is stored rather than left to the UI even though it is RMSE squared,
    because a reader comparing a reported MSE against a reported RMSE should
    not have to trust that two different places rounded the same way.
    """
    import time
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_pred, dtype=float)
    err = yp - yt
    return {
        "mse": round(float(np.mean(err ** 2)), 6),
        "n_rows": int(len(yt) + n_train),
        "n_train": int(n_train),
        "n_test": int(len(yt)),
        "n_features": len(feats),
        "feature_names": list(feats),
        "mean_actual": round(float(yt.mean()), 6),
        # The spread of the TARGET on these rows, which is the yardstick R2 is
        # measured against: R2 = 1 - (rmse/std_actual)^2. Without it a negative
        # R2 looks like a broken run. Scoping to one crop cuts the spread from
        # 19.3 t/ha to 0.69, so an error that is modest pooled is disastrous
        # within a crop at an unchanged RMSE. Reported so the sign is readable.
        "std_actual": round(float(yt.std()), 6),
        "mean_predicted": round(float(yp.mean()), 6),
        "bias": round(float(err.mean()), 6),
        "residual_min": round(float(err.min()), 6),
        "residual_max": round(float(err.max()), 6),
        "residual_std": round(float(err.std()), 6),
        "within_1": round(float(np.mean(np.abs(err) <= 1.0)), 4),
        "within_2": round(float(np.mean(np.abs(err) <= 2.0)), 4),
        "duration_s": round(time.time() - started, 1),
        # What the numbers above were actually measured on. Without it two runs
        # over different crops are indistinguishable on screen except by the
        # foreign keys, which name the intent rather than the evidence.
        "scope": dict(scope) if scope else None,
    }


def _regression_metrics(y_true, y_pred) -> dict:
    from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
    return {
        "output_type": "regression",
        "r2": round(float(r2_score(y_true, y_pred)), 6),
        "rmse": round(float(np.sqrt(mean_squared_error(y_true, y_pred))), 6),
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 6),
    }


def _classification_metrics(y_true, y_pred, labels) -> dict:
    """Metrics for a bucketed output.

    `zero_division=0` matters: a class the model never predicts has undefined
    precision, and the alternative to reporting 0 is a warning plus a NaN that
    then renders as a blank cell on screen 4.
    """
    from sklearn.metrics import (
        accuracy_score, confusion_matrix, f1_score, precision_score, recall_score,
    )
    return {
        "output_type": "classification",
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 6),
        "precision_score": round(float(precision_score(
            y_true, y_pred, average="macro", zero_division=0)), 6),
        "recall": round(float(recall_score(
            y_true, y_pred, average="macro", zero_division=0)), 6),
        "f1_score": round(float(f1_score(
            y_true, y_pred, average="macro", zero_division=0)), 6),
        "confusion_matrix": {
            "labels": list(labels),
            "matrix": confusion_matrix(y_true, y_pred, labels=labels).tolist(),
        },
    }


# Yield-category buckets, in t/ha. Used only when a run asks for
# output_type='classification'; the boundaries are the ones the farmer-side
# advisory language already uses for low / moderate / good / high.
BUCKETS = ((1.5, "low"), (3.0, "moderate"), (4.5, "good"), (float("inf"), "high"))


def _bucket(v: float) -> str:
    for edge, name in BUCKETS:
        if v < edge:
            return name
    return BUCKETS[-1][1]


# ----------------------------------------------------------------- training

def _bounded_int(config: dict, key: str, default: int, lo: int, hi: int) -> int:
    """One hyper-parameter, coerced and range-checked.

    THE BROWSER'S min/max ARE NOT A CONTROL HERE. The model_runs row is inserted
    by the CLIENT -- the insert policy pins status, job_status and the metric
    columns, but run_config is free-form JSON, so anything that can reach
    PostgREST can ask this service for any hyper-parameter it likes. Unbounded,
    `n_estimators: 50000000` is a worker thread that never returns and a process
    that runs the host out of memory, from an ordinary researcher account.
    Bounds match the portal's inputs, so a legitimate user never meets them.

    A non-numeric value is rejected with its own message rather than raising a
    bare ValueError, which would surface to the screen as an unexplained
    "invalid literal for int()".
    """
    raw = config.get(key)
    if raw is None or raw == "":
        return default
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        raise DatasetInvalid(f"{key} must be a whole number, got {raw!r}.") from None
    if not lo <= v <= hi:
        raise DatasetInvalid(f"{key} must be between {lo} and {hi}, got {v}.")
    return v


class SequenceLSTM:
    """LSTM over the five season stages, plus the static features (crop
    one-hot, weather, soil) joined after the recurrent layer.

    sklearn-shaped -- fit(X, y) / predict(X) on the flat matrix, columns named
    by `feats` -- so training, evaluation and the artefact format need no LSTM
    special case. Weights are kept as numpy arrays, so the pickle does not
    depend on the torch version that wrote it.

    Target is log1p(yield): yields span 0.7 to 65 t/ha, and squared error on
    the raw scale would spend the whole fit on sugarcane.
    """

    def __init__(self, feats, hidden_size=32, epochs=300, seed=42):
        self.feats, self.hidden_size, self.epochs, self.seed = list(feats), hidden_size, epochs, seed

    def _split(self, X):
        seq_ix = [self.feats.index(c) for c in SEQUENCE_COLUMNS]
        st_ix = [i for i in range(len(self.feats)) if i not in set(seq_ix)]
        # columns are step-major (q1 ndvi..nbr, q2 ...), so this reshape is (n, steps, indices)
        seq = X[:, seq_ix].reshape(len(X), SEQUENCE_STEPS, len(INDEX_COLUMNS))
        return seq, X[:, st_ix]

    def _net(self, n_static):
        import torch
        from torch import nn

        h = self.hidden_size

        class Net(nn.Module):
            def __init__(self):
                super().__init__()
                self.lstm = nn.LSTM(len(INDEX_COLUMNS), h, batch_first=True)
                self.head = nn.Sequential(nn.Linear(h + n_static, 64), nn.ReLU(), nn.Linear(64, 1))

            def forward(self, seq, static):
                _, (hn, _) = self.lstm(seq)
                return self.head(torch.cat([hn[-1], static], dim=1)).squeeze(1)

        return Net()

    def fit(self, X, y):
        import torch

        torch.manual_seed(self.seed)
        rng = np.random.default_rng(self.seed)
        seq, st = self._split(np.asarray(X, float))
        self.seq_mu, self.seq_sd = seq.mean((0, 1)), seq.std((0, 1)) + 1e-6
        self.st_mu, self.st_sd = st.mean(0), np.where(st.std(0) > 0, st.std(0), 1.0)
        t = np.log1p(np.clip(np.asarray(y, float), 0, None))
        self.y_mu, self.y_sd = t.mean(), t.std() + 1e-6
        # Predictions are capped to the trained yield range: an input unlike any
        # training row can drive the output far outside it, and expm1 of that
        # overflowed to inf (seen on one leave-one-season-out fold).
        self.t_lo, self.t_hi = float(t.min()), float(t.max())

        S = torch.tensor((seq - self.seq_mu) / self.seq_sd, dtype=torch.float32)
        F = torch.tensor((st - self.st_mu) / self.st_sd, dtype=torch.float32)
        T = torch.tensor((t - self.y_mu) / self.y_sd, dtype=torch.float32)

        # 10% of the TRAIN half held back for early stopping; the test half
        # is never seen here.
        order = rng.permutation(len(T))
        n_val = max(1, len(T) // 10)
        va, tr = order[:n_val], order[n_val:]

        net = self._net(F.shape[1])
        opt = torch.optim.Adam(net.parameters(), lr=1e-3, weight_decay=1e-4)
        loss_fn = torch.nn.MSELoss()
        best, best_state, patience = float("inf"), None, 0
        for _ in range(self.epochs):
            net.train()
            for b in np.array_split(rng.permutation(tr), max(1, len(tr) // 64)):
                opt.zero_grad()
                loss_fn(net(S[b], F[b]), T[b]).backward()
                opt.step()
            net.eval()
            with torch.no_grad():
                v = loss_fn(net(S[va], F[va]), T[va]).item()
            if v < best - 1e-5:
                best, patience = v, 0
                best_state = {k: p.detach().clone() for k, p in net.state_dict().items()}
            else:
                patience += 1
                if patience >= 30:
                    break
        net.load_state_dict(best_state)
        self.state = {k: p.numpy() for k, p in best_state.items()}
        self.n_static = F.shape[1]
        return self

    def predict(self, X):
        import torch

        net = self._net(self.n_static)
        net.load_state_dict({k: torch.tensor(v) for k, v in self.state.items()})
        net.eval()
        seq, st = self._split(np.asarray(X, float))
        with torch.no_grad():
            out = net(torch.tensor((seq - self.seq_mu) / self.seq_sd, dtype=torch.float32),
                      torch.tensor((st - self.st_mu) / self.st_sd, dtype=torch.float32)).numpy()
        lo, hi = getattr(self, "t_lo", -np.inf), getattr(self, "t_hi", np.inf)  # pre-cap artefacts
        return np.expm1(np.clip(out * self.y_sd + self.y_mu, lo, hi))


def _fit(model_type: str, X, y, config: dict, feats: list[str]):
    """Fit one model type. Every branch returns an object with .predict(X)."""
    if model_type == "RandomForest":
        from sklearn.ensemble import RandomForestRegressor
        return RandomForestRegressor(
            n_estimators=_bounded_int(config, "n_estimators", 500, 10, 2000),
            max_depth=_bounded_int(config, "max_depth", 25, 2, 60),
            random_state=42,
            n_jobs=-1,
        ).fit(X, y)

    if model_type == "XGBoost":
        from sklearn.compose import TransformedTargetRegressor
        from xgboost import XGBRegressor
        # Fitted on log1p(yield). On raw t/ha, boosting spends its capacity on
        # sugarcane and potato (25-65 t/ha) and wrecks the 1-3 t/ha crops:
        # leave-one-season-out R2 within rice was -7.3 while the pooled score
        # still read 0.91. On the log scale, mean per-crop R2 went -1.01 -> 0.18.
        return TransformedTargetRegressor(regressor=XGBRegressor(
            n_estimators=_bounded_int(config, "n_estimators", 500, 10, 2000),
            # 6, not the forest's 25: boosted trees are shallow by design, and
            # deep ones memorise these few thousand rows.
            max_depth=_bounded_int(config, "max_depth", 6, 2, 60),
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            random_state=42,
            n_jobs=-1,
        ), func=np.log1p, inverse_func=np.expm1).fit(X, np.clip(y, 0, None))

    if model_type == "LSTM":
        return SequenceLSTM(
            feats,
            hidden_size=_bounded_int(config, "hidden_size", 32, 4, 256),
            epochs=_bounded_int(config, "epochs", 300, 10, 2000),
        ).fit(X, y)

    raise DatasetInvalid(f"{model_type} has no fitter wired up.")


def _next_version_label(model_type: str) -> str:
    """`RandomForest-v3`, derived from the HIGHEST existing label of this type.

    NOT A ROW COUNT. A count is wrong twice over: this runs from inside
    _run_training, so the row being named is already in the table and the count
    includes it (which made the first model of a type come out as "v2"); and a
    count silently reuses a number after any row is removed, producing two
    versions with the same label and no constraint to catch it.

    Reading the maximum suffix already in use is immune to both. The row being
    labelled does not interfere because its own version_label is still null
    until this returns.
    """
    rows = (db().table("model_runs").select("version_label")
            .eq("run_kind", "training").eq("model_type", model_type)
            .not_.is_("version_label", "null").execute().data or [])
    used = []
    for r in rows:
        m = re.search(r"-v(\d+)$", r["version_label"] or "")
        if m:
            used.append(int(m.group(1)))
    return f"{model_type}-v{(max(used) + 1) if used else 1}"


def _run_training(run: dict) -> dict:
    import time
    started = time.time()
    run_id = run["id"]
    model_type = run["model_type"]
    config = run.get("run_config") or {}

    if model_type not in TRAINABLE:
        raise DatasetInvalid(
            f"{model_type} cannot be trained here; trainable types are {', '.join(sorted(TRAINABLE))}."
        )

    ds = (db().table("dataset_versions").select("*")
          .eq("id", run["dataset_version_id"]).single().execute().data)
    if not ds:
        raise DatasetInvalid("The run references a dataset_version that no longer exists.")
    if not ds["schema_validated"]:
        raise DatasetInvalid(
            f"dataset_version {ds['id'][:8]} failed schema validation and cannot "
            "be trained on. Upload a corrected file."
        )
    path = _dataset_path(ds)

    scope = _scope_of(run)
    _log(run_id, f"loading {path.name}"
          + (" scoped to " + ", ".join(f"{k}={v}" for k, v in scope.items())
             if scope else " (no scope filter: every row in the file)"))
    X, y, feats, meta = _load_matrix(path, scope, sequence=model_type == "LSTM", with_meta=True)
    _log(run_id, f"{len(y)} rows, {len(feats)} features: {', '.join(feats)}")
    if meta["synthetic"].any():
        _log(run_id, f"{int(meta['synthetic'].sum())} synthetic rows: used for training only, "
                     "never scored")

    mode = str(config.get("split_mode") or "season_holdout").lower()
    ratio = 0.8
    if mode == "random":
        # The cast is guarded, because a non-numeric train_split in the
        # client-written run_config would otherwise surface as a bare "could
        # not convert string to float" with no indication of which field.
        raw_ratio = config.get("train_split", 0.8)
        try:
            ratio = float(raw_ratio)
        except (TypeError, ValueError):
            raise DatasetInvalid(f"train_split must be a number, got {raw_ratio!r}.") from None
        if not 0.1 <= ratio <= 0.95:
            raise DatasetInvalid(f"train_split must be between 0.1 and 0.95, got {ratio}.")
    folds, split_desc = _folds(mode, len(y), meta, ratio)
    _log(run_id, f"split: {split_desc}")

    parent = run.get("parent_model_run_id")
    if parent:
        # RETRAIN. A tree ensemble has no warm start across a changed feature
        # set, so this is an honest refit that RECORDS its lineage rather than
        # pretending to continue the parent's fit. parent_model_run_id is the
        # link; the parent's own weights are untouched and its status is
        # irrelevant to the child, which is always a candidate.
        _log(run_id, f"retrain: lineage recorded from parent {parent[:8]}, "
                     "refitting from scratch on the selected dataset")

    from sklearn.metrics import r2_score

    te_all, pred_all, per_season = [], [], {}
    for k, (tr, te) in enumerate(folds, 1):
        _log(run_id, f"fitting {model_type} on {len(tr)} rows, scoring {len(te)}"
                     + (f" (fold {k}/{len(folds)})" if len(folds) > 1 else "") + " ...")
        model = _fit(model_type, X[tr], y[tr], config, feats)
        p = model.predict(X[te])
        te_all.append(te)
        pred_all.append(p)
        for s in sorted(set(meta["season"][te])):
            m = meta["season"][te] == s
            if s and m.sum() >= 2:
                per_season[str(s)] = round(float(r2_score(y[te][m], p[m])), 4)
    te_idx = np.concatenate(te_all)
    yte, pred = y[te_idx], np.concatenate(pred_all)
    n_train = len(folds[0][0])
    if len(folds) > 1:
        # Every season was scored by a model that never saw it; the model that
        # is SAVED is fitted on all rows, as the scores describe this recipe.
        _log(run_id, f"final fit on all {len(y)} rows for the saved artefact ...")
        model = _fit(model_type, X, y, config, feats)
        n_train = len(y)

    want = (config.get("output_type") or "regression").lower()
    report = _report(yte, pred, feats=feats, n_train=n_train, n_test=len(yte),
                     started=started, scope=scope)
    report["split"] = {"mode": mode, "description": split_desc, "per_season_r2": per_season}
    report["n_rows"] = int(len(y))   # train + test double-counts under LOSO
    if want == "classification":
        yt = [_bucket(v) for v in yte]
        yp = [_bucket(v) for v in pred]
        labels = [name for _, name in BUCKETS]
        metrics = _classification_metrics(yt, yp, labels)
        _log(run_id, f"accuracy {metrics['accuracy']:.4f}  f1 {metrics['f1_score']:.4f}")
    else:
        metrics = _regression_metrics(yte, pred)
        _log(run_id, f"R2 {metrics['r2']:.4f}  RMSE {metrics['rmse']:.4f}  "
                     f"MSE {report['mse']:.4f}  MAE {metrics['mae']:.4f}")

    label = _next_version_label(model_type)
    art = MODEL_DIR / f"{run_id}.pkl"
    joblib.dump(
        {"model": model, "feature_names": feats, "model_type": model_type,
         "version_label": label, "dataset_version_id": ds["id"],
         "run_config": config, "metrics": metrics},
        art,
    )
    _log(run_id, f"saved {label} -> {art.name}")

    # XGBoost sits inside a log-target wrapper; its importances are on the inner model.
    importances = getattr(getattr(model, "regressor_", model), "feature_importances_", None)
    cfg = dict(config)
    cfg["artifact"] = str(art.relative_to(MODEL_DIR.parents[2]))
    cfg["feature_names"] = feats
    if importances is not None:
        # Feature importance for screen 5 rides in run_config rather than
        # getting its own table: it is one short vector per run, it is written
        # once and never queried across runs, and a table would need its own
        # policies for no gain.
        cfg["feature_importance"] = {
            f: round(float(v), 6) for f, v in zip(feats, importances)
        }
    cfg["report"] = report
    return {**metrics, "version_label": label, "run_config": cfg}


# --------------------------------------------------------------- evaluation

def _run_evaluation(run: dict) -> dict:
    """ACTION A. Score saved model versions against a dataset. Writes nothing
    except this run's own row -- no selected model's status, metrics or
    artefact is touched, which is what makes running the production model safe.
    """
    import time
    started = time.time()
    run_id = run["id"]
    selected = list(run.get("models_selected") or [])
    if not selected:
        raise DatasetInvalid("No models were selected for this evaluation.")

    ds = (db().table("dataset_versions").select("*")
          .eq("id", run["dataset_version_id"]).single().execute().data)
    if not ds:
        raise DatasetInvalid("The run references a dataset_version that no longer exists.")
    if not ds["schema_validated"]:
        raise DatasetInvalid(
            f"dataset_version {ds['id'][:8]} failed schema validation and cannot "
            "be evaluated against. Upload a corrected file."
        )
    path = _dataset_path(ds)

    scope = _scope_of(run)
    if scope:
        _log(run_id, "scoped to "
             + ", ".join(f"{k}={v}" for k, v in scope.items()))
    versions = (db().table("model_runs")
                .select("id,version_label,model_type,status,run_config")
                .in_("id", selected).eq("run_kind", "training").execute().data or [])
    # Load the sequence block only when a selected model was trained on it, so
    # an all-forest comparison reports the same feature list as before.
    wants_seq = any(v["model_type"] == "LSTM" for v in versions)
    try:
        X, y, feats = _load_matrix(path, scope, sequence=wants_seq)
    except DatasetInvalid:
        if not wants_seq:
            raise
        # No sequence columns: the LSTMs are skipped below by the name check,
        # and the other models are still scored.
        X, y, feats = _load_matrix(path, scope)
    _log(run_id, f"evaluating {len(selected)} model(s) on {len(y)} rows from {path.name}")
    found = {v["id"] for v in versions}
    for missing in set(selected) - found:
        _log(run_id, f"skipped {missing[:8]}: not a training row")

    per_model = {}
    want = (run.get("run_config") or {}).get("output_type", "regression").lower()
    scored = []
    preds = {}

    for v in versions:
        art = MODEL_DIR / f"{v['id']}.pkl"
        if not art.exists():
            _log(run_id, f"skipped {v['version_label'] or v['id'][:8]}: artefact missing "
                         "(trained before artefact storage, or the file was removed)")
            continue
        bundle = joblib.load(art)
        names = bundle.get("feature_names") or feats
        # ALIGN BY NAME, never by position. A model trained on a dataset that
        # carried soil columns has a wider matrix than one that did not, and
        # feeding it this file's columns in this file's order would score it on
        # the wrong variables and report the result as real.
        if [n for n in names if n not in feats]:
            _log(run_id, f"skipped {v['version_label']}: needs feature(s) "
                         f"{[n for n in names if n not in feats]} this dataset does not have")
            continue
        cols = [feats.index(n) for n in names]
        pred = bundle["model"].predict(X[:, cols])

        # A model with no crop feature cannot tell one crop from another, so on
        # crop-scoped rows it predicts something near the POOLED mean while the
        # scope has narrowed the target's spread. The result is a large negative
        # R2 that looks like a failed run and is really a mismatched model, so
        # say so against the model rather than leaving the number unexplained.
        if "crop_type" in scope and not any(n.startswith("crop_") for n in names):
            _log(run_id,
                 f"note: {v['version_label'] or v['id'][:8]} was trained without any "
                 f"crop feature ({len(names)} features: {', '.join(names)}), so it "
                 f"cannot distinguish {scope['crop_type']} from the other crops. "
                 "Expect a large negative R2 -- it is being judged against the "
                 "spread of one crop while predicting near the all-crop mean.")

        if want == "classification":
            m = _classification_metrics([_bucket(a) for a in y],
                                        [_bucket(p) for p in pred],
                                        [n for _, n in BUCKETS])
        else:
            m = _regression_metrics(y, pred)
        per_model[v["version_label"] or v["id"]] = {**m, "status": v["status"]}
        # Keep each model's predictions, so the residual block in the report can
        # be computed for whichever one scores best rather than for an arbitrary
        # member of the comparison.
        scored.append(m)
        preds[id(m)] = pred
        head = (f"R2 {m['r2']:.4f}" if want != "classification"
                else f"accuracy {m['accuracy']:.4f}")
        _log(run_id, f"{v['version_label']} [{v['status']}]  {head}")

    if not scored:
        raise DatasetInvalid(
            "None of the selected models could be scored on this dataset. See the "
            "run log for the reason against each."
        )

    # The run row carries the BEST score so screen 4 can sort on one column;
    # run_config.per_model holds every model's numbers for the side-by-side.
    if want == "classification":
        best = max(scored, key=lambda m: m["accuracy"])
    else:
        best = max(scored, key=lambda m: m["r2"])
    best_pred = preds[id(best)]
    cfg = dict(run.get("run_config") or {})
    cfg["per_model"] = per_model
    cfg["feature_names"] = feats
    # Evaluation scores the WHOLE dataset -- there is no train half -- so
    # n_train is 0 and n_test is every row. Stating that explicitly stops the
    # screen reading an evaluation as a training with a 0% split.
    cfg["report"] = {**_report(y, best_pred, feats=feats, n_train=0, scope=scope,
                               n_test=len(y), started=started),
                     # NOT "scope" -- that key holds the crop/district/season
                     # filter, and overwriting it with this sentence made a
                     # wheat-only evaluation report itself as "whole dataset".
                     "split_note": "every scoped row scored; an evaluation has "
                                   "no train half to hold back",
                     "models_scored": len(scored)}
    return {**best, "run_config": cfg}


# ------------------------------------------------------------------ driver

def _execute(run_id: str, claimed: bool = False) -> None:
    """Run one job. `claimed` means the caller already flipped the row from
    queued to running atomically (POST /research/runs/{id}/start does)."""
    try:
        run = (db().table("model_runs").select("*").eq("id", run_id)
               .single().execute().data)
        if not run:
            return
        if not claimed:
            if run["job_status"] != "queued":
                # Already picked up. Returning rather than raising keeps a
                # double-POST idempotent instead of running the job twice.
                return
            _patch(run_id, job_status="running", started_at=_now())
        _log(run_id, f"started {run['run_kind']} for {run['model_type']}")

        result = (_run_training(run) if run["run_kind"] == "training"
                  else _run_evaluation(run))

        _patch(run_id, job_status="completed", completed_at=_now(), **result)
        _log(run_id, "completed")

    except DatasetInvalid as e:
        # An expected, explainable failure: show the researcher the reason.
        _log(run_id, f"failed: {e}")
        try:
            _patch(run_id, job_status="failed", completed_at=_now(),
                   error_message=str(e)[:1000])
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001 - the thread must not die silently
        # An unexpected failure. The traceback goes to the log table so it is
        # diagnosable from the portal, and error_message carries a short form.
        _log(run_id, "failed: " + traceback.format_exc()[-1800:])
        try:
            _patch(run_id, job_status="failed", completed_at=_now(),
                   error_message=f"{type(e).__name__}: {e}"[:1000])
        except Exception:  # noqa: BLE001
            pass


def start(run_id: str) -> None:
    """Execute a run the caller has already claimed, on a daemon thread."""
    threading.Thread(target=_execute, args=(run_id, True), daemon=True).start()


def reap_stale() -> int:
    """Mark runs that were `running` when the service died as failed.

    Called at startup. Without this a job interrupted by a restart stays
    `running` forever and the portal shows a spinner that never resolves.
    """
    try:
        rows = (db().table("model_runs").select("id")
                .in_("job_status", ["running", "queued"]).execute().data or [])
        for r in rows:
            db().table("model_runs").update({
                "job_status": "failed",
                "completed_at": _now(),
                "error_message": "Interrupted: the ML service restarted while this "
                                 "job was in flight. Trigger it again.",
            }).eq("id", r["id"]).execute()
            _log(r["id"], "failed: service restarted while this job was in flight")
        return len(rows)
    except Exception:  # noqa: BLE001 - startup must not be blocked by this
        return 0
