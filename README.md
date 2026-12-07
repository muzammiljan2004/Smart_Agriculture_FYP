# Smart Agriculture — Farmer Portal (MVP)

Crop yield prediction for **Sheikhupura, Punjab** / **wheat** / **Random Forest**.

```
frontend/     React 18 + Vite + Tailwind + Leaflet. Talks to Supabase directly
              for CRUD, and to ml-service for predictions.
ml-service/   FastAPI. Owns Google Earth Engine + the ML model. Writes to
              Supabase with the service_role key.
supabase/     Migrations (schema + RLS).
```

Split rationale: anything needing Python (GEE, sklearn) lives in `ml-service`;
anything that is a plain table read/write goes straight to Supabase from the
browser so we don't write a CRUD API we don't need. Two people can work on the
two folders without touching each other's files.

## 1. Supabase setup

1. Create a free project at supabase.com. Region: any (Singapore is closest).
2. **SQL Editor** → paste `supabase/migrations/20260919000000_init.sql` → Run.
   (Or `supabase db push` if you install the CLI — not required.)
3. **Authentication → Providers → Email**: enabled by default. For local dev turn
   **Confirm email** OFF, otherwise every test signup needs an inbox.
4. **Project Settings → API**, copy:
   - Project URL + `anon` key → `frontend/.env`
   - `service_role` key → `ml-service/.env` — **server only**. It bypasses RLS;
     if it reaches the browser bundle, every farmer's data is public.

## 2. ml-service

```bash
cd ml-service

# Windows
py -m venv .venv
.venv\Scripts\activate

# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
```

```bash
pip install -r requirements.txt
cp .env.example .env                              # fill in the values
python -m scripts.train_temporal_landsat --save   # builds the production model
                                                  # app/model_temporal_landsat.pkl
python -m scripts.train_real                      # builds app/model.pkl from the
                                                  # committed real dataset (~30s,
                                                  # no GEE credentials needed)
uvicorn app.main:app --reload                     # http://localhost:8000/docs
```

Google Earth Engine (one-time, only needed for the GEE script in step 4):

```bash
earthengine authenticate
```

Populate `satellite_features` for a farm. The geometry is a circle around the
farm's own pin, sized from `area_hectares`, and the window comes from its crop
and sowing date:

```bash
curl "http://localhost:8000/farms/<farm_id>/timeseries?refresh=true" \
  -H "Authorization: Bearer <supabase access token>"
```

This replaces `scripts/fetch_satellite_data.py`, which was deleted: it read a
district bounding box, so every farm in a district received byte-identical
indices, and it only ever held boxes for Sheikhupura, Okara and Sahiwal.

Build the training CSV (3 districts x 5 seasons):

```bash
python -m scripts.fetch_historical_ndvi              # wheat / rabi
python -m scripts.fetch_historical_ndvi --crop rice  # rice / kharif
```

The production dataset is `ml-service/data/training_data_real.csv` (PBS district
yields joined to Sentinel-2 composites); retrain with `python -m scripts.train_real`. **Until rice rows have yields,
the model refuses rice predictions with a 422** rather than returning a
wheat-shaped guess — see `trained_crops` in `GET /health`.

## 3. frontend

```bash
cd frontend
npm install
cp .env.example .env                              # fill in the values
npm run dev                                       # http://localhost:5173
```

Four pages are served, one per Vite entry point:

| URL | What |
|---|---|
| `/` | Public landing page — picks a portal. No JS, no auth. |
| `/farmer.html` | Farmer portal. Open sign-up. |
| `/government.html` | Government portal. Invite only — see `docs/government_portal.md`. |
| `/research.html` | Researcher portal. Invite only — see `docs/researcher_portal.md`. |

The farmer app used to be at `/`; it moved to `/farmer.html` when the landing
page took the root.

Run both at once — two terminals. The frontend expects ml-service on
`VITE_ML_API_URL`.

The trained model is NOT committed. `data/training_data_real.csv` (170 rows,
90 minutes of Earth Engine) is, and the model is 30 seconds of CPU away from
it with a fixed `random_state`, so every teammate builds an identical one.
Committing the pickle would add ~4.7 MB of undeltifiable binary to git history
per retrain.

## Verifying the model claims

Everything below reads committed CSVs. **No Earth Engine account, no Supabase
keys, no `.env`** — clone, install requirements, run. Each takes seconds to a
few minutes.

```bash
cd ml-service

# Is the registry consistent with agriculture Punjab actually practises?
# Joins measured district soil pH to PBS area records. Exits non-zero if any
# crop's tolerance range excludes ground that demonstrably grows it.
python -m scripts.check_registry

# Train and score the production model. ~25s.
# Refuses to run if the CSV holds a crop the feature vector cannot represent,
# rather than dropping those rows silently.
python -m scripts.train_real --no-save

# WHY the satellite features do not predict yield. Six checks. ~1 min
# (checks 5-6 need Earth Engine and skip themselves without it).
python -m scripts.diagnose_signal

# The honest metric: yield ANOMALY, district-crop norm divided out,
# baseline rebuilt inside every fold. Includes the PLACEBO control. ~5 min.
python -m scripts.evaluate_anomaly
```

### Reading the numbers

`scripts.train_real` reports a pooled R² around 0.92. **That figure is not a
yield-prediction result and should not be quoted as one.** Yields span 0.83
t/ha (jowar) to 63.5 (sugarcane), so 92% of all variance is *between* crops
and a lookup table knowing only the crop name scores about the same.
`diagnose_signal` demonstrates this; `evaluate_anomaly` removes it.

Four numbers, four different questions:

| metric | what is held out | result |
|---|---|---|
| CV | nothing — same districts and seasons | 0.918 |
| holdout | 2021-22, 2022-23 — but districts were seen | 0.921 |
| GroupKFold | whole districts | 0.898 |
| **anomaly + GroupKFold** | districts *and* the district-crop norm | **~0.00** |

The last row is the generalisation result. A **placebo** of six random
constants per district scores at the *top* of that column, beating satellite
indices, soil and weather alike — which is the finding: district-aggregated
optical imagery cannot isolate one crop's yield in a mixed-crop landscape.

### Landsat 8/9 as a second source

```bash
cd ml-service
python -m scripts.fetch_landsat_observations   # ~25 min of Earth Engine -> data/landsat_observations_raw.csv
python -m scripts.train_landsat                # S2 vs S2+Landsat vs Landsat-only, ablations, LOSO
python -m scripts.train_landsat --save         # also writes app/model_landsat.pkl (never model.pkl)
python -m tests.test_landsat                   # offline: scaling, QA bits, naming, parity
```

Results land in `experimental/landsat/results.json`. Per-farm Landsat is
fetched with `GET /farms/{id}/landsat?refresh=true` into `landsat_observations`
(migration `20261204120000_landsat_observations.sql`, applied by hand).

### Serving the Sentinel-2 + temporal + Landsat model

The best model of the experiment grid (leave-one-season-out mean per-crop R²
0.289 vs 0.113 for `model.pkl`, MAE 2.53 vs 2.86 t/ha):

```bash
python -m scripts.train_temporal_landsat --save   # writes app/model_temporal_landsat.pkl
python -m tests.test_temporal_landsat             # offline: served input == training input
```

**This is the production model for every portal.** `app/main.py`
`PRODUCTION_MODEL` names it; the farmer API serves it, and
`scripts.seed_gov_portal` / `scripts.refresh_gov_season` load the same file for
the government and researcher tables (`gov_yield_predictions`). To fall back to
the 5-index forest everywhere, set in `ml-service/.env` and restart:

```
ML_MODEL=model.pkl
```

With it served, "Fetch satellite imagery" (`/timeseries?refresh=true`) also
fetches the farm's Landsat series, and `/predict` computes the temporal
columns from the farm's own in-season series with `app/temporal.py` — the
function the training rows were built with.

### Module self-checks

Each runs offline and asserts its own invariants:

```bash
python -m app.crops        # one-hot layout, sowing windows, rotation rules
python -m app.growth       # phenology, harvest dates, multi-pick crops
python -m app.suitability  # FAO S1/S2/S3/N, sowing windows, year wrap
python -m app.weather      # stage sensitivity, hazard thresholds
python -m tests.test_inference_vector   # model input assembled BY NAME
```

`app.gee` also has one, but it needs Earth Engine auth:

```bash
earthengine authenticate
python -m app.gee
```

## Tests

```bash
cd ml-service
python tests/test_ownership.py   # 403 on another farmer's farm
python tests/test_pipeline.py    # growth, alerts, PDF, multi-farm
```

Both hit the LIVE Supabase project: they create throwaway accounts and farms
and delete them in a `finally` block. Nothing persists.

## Status

- [x] 1. Project structure
- [x] 2. Schema + RLS migration
- [x] 3. FastAPI `/predict` + Random Forest
- [x] 4. GEE Sentinel-2 script + `GET /farms/{id}/predict`
- [x] 5. React auth, farm form, dashboard
- [x] 6. JWT ownership check on /farms/{id}/predict (403)
- [x] 7. Multi-farm switcher
- [x] 8. District + crop dropdowns, honesty caveats, "model: preliminary"
- [x] 9. Confidence interval, district comparison, YoY trend
- [x] 10. Growth-stage tracker
- [x] 11. Drought + low-yield alerts, Gmail SMTP, alerts table
- [x] 12. One-page PDF report
