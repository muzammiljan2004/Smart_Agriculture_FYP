"""Prediction behaviour through GET /farms/{id}/predict and predict()."""
import json
import math
from pathlib import Path

import numpy as np
import pytest

from app import main
from app.crops import CROPS, INDEX_FEATURES
from tests.support.fakes import FARMER_A, bearer, sat_row

ROOT = Path(__file__).resolve().parents[2]
DISTRICTS = sorted(json.loads((ROOT / "frontend/src/gov/data/punjab_districts.json")
                              .read_text(encoding="utf-8"))["districts"])


def _predict(client, f):
    return client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))


def test_valid_wheat_farm_gets_plausible_yield_with_caveats(client, seed_farm):
    f = seed_farm(crop="wheat")
    r = _predict(client, f)
    assert r.status_code == 200, r.text
    p = r.json()
    assert 0.5 <= p["predicted_yield"] <= 8.0
    lo, hi = p["confidence_interval"]
    assert lo <= p["predicted_yield"] <= hi
    assert p["unit"] == "t/ha" and p["crop_type"] == "wheat"
    assert isinstance(p["caveats"], list) and p["caveats"]   # no district yields seeded


def test_unseen_crop_is_refused(client, seed_farm, bundle, monkeypatch):
    monkeypatch.setattr(main, "_bundle", {**bundle, "trained_crops": ["wheat"]})
    f = seed_farm(crop="rice")
    r = _predict(client, f)
    assert r.status_code == 422 and "no training rows for 'rice'" in r.json()["detail"]


def test_unknown_crop_is_400(client):
    r = client.post("/predict", json={"ndvi": .5, "evi": .3, "ndwi": .1, "savi": .3,
                                      "nbr": .2, "crop_type": "banana"},
                    headers=bearer(FARMER_A))
    assert r.status_code == 400 and "unknown crop" in r.json()["detail"]


def test_pre_sowing_imagery_is_refused(client, fake_db, seed_farm):
    f = seed_farm(crop="wheat", series=False)
    season = main.current_season("wheat")
    w0, w1 = main.season_window("wheat", season)
    # Sown on the window's last day: every in-window image predates sowing.
    f["planting_date"] = w1
    fake_db.tables["satellite_features"] = [sat_row(f["id"], w0)]
    r = _predict(client, f)
    assert r.status_code == 422 and "before" in r.json()["detail"]


def test_no_imagery_is_404_with_instructions(client, seed_farm):
    f = seed_farm(series=False)
    r = _predict(client, f)
    assert r.status_code == 404 and "refresh=true" in r.json()["detail"]


def test_fully_cloudy_rows_are_skipped_not_used(client, fake_db, seed_farm):
    f = seed_farm(series=False)
    w0, _ = main.season_window("wheat", main.current_season("wheat"))
    fake_db.tables["satellite_features"] = [
        sat_row(f["id"], w0, **{k: None for k in INDEX_FEATURES})]
    r = _predict(client, f)
    assert r.status_code == 404            # treated as no observation, never as zeros


def test_bare_field_is_refused_not_predicted(client, fake_db, seed_farm):
    f = seed_farm(series=False)
    w0, _ = main.season_window("wheat", main.current_season("wheat"))
    from datetime import date, timedelta
    d0 = max(date.fromisoformat(w0), date.fromisoformat(f["planting_date"]))
    fake_db.tables["satellite_features"] = [
        sat_row(f["id"], (d0 + timedelta(days=10 * i)).isoformat(), ndvi=0.15)
        for i in range(8)]
    r = _predict(client, f)
    assert r.status_code == 422 and "No active crop vegetation" in r.json()["detail"]


def test_prediction_is_deterministic(client, seed_farm):
    f = seed_farm()
    a, b = _predict(client, f).json(), _predict(client, f).json()
    assert a["predicted_yield"] == b["predicted_yield"]
    assert a["confidence_interval"] == b["confidence_interval"]


@pytest.mark.parametrize("crop", CROPS)
def test_never_negative_or_nan_for_any_crop_and_input(bundle, crop):
    rng = np.random.default_rng(0)
    grid = list(rng.uniform(-1, 1, size=(40, 5))) + [np.full(5, -1.0), np.full(5, 1.0),
                                                      np.zeros(5)]
    for v in grid:
        p = main.predict(main.Features(crop_type=crop, **dict(zip(INDEX_FEATURES, v))))
        assert math.isfinite(p.predicted_yield) and p.predicted_yield >= 0
        assert all(math.isfinite(x) and x >= 0 for x in p.confidence_interval)


@pytest.mark.slow
@pytest.mark.parametrize("district", DISTRICTS)
def test_every_district_and_crop_combination(client, seed_farm, district):
    for crop in CROPS:
        f = seed_farm(crop=crop, district=district)
        r = _predict(client, f)
        assert r.status_code == 200, (district, crop, r.text)
        y = r.json()["predicted_yield"]
        assert math.isfinite(y) and y >= 0, (district, crop, y)


def test_caveats_follow_the_data(client, fake_db, seed_farm):
    f = seed_farm(district="Okara")
    before = _predict(client, f).json()["caveats"]
    assert any("No wheat yield records for Okara" in c for c in before)

    fake_db.tables["district_yields"] = [
        {"district": "Okara", "crop_type": "wheat", "season": s, "yield_t_ha": y,
         "source": "PBS"} for s, y in (("2022-23", 3.1), ("2023-24", 3.3))]
    after = _predict(client, f).json()
    assert not any("No wheat yield records" in c for c in after["caveats"])
    assert after["district_average"] == 3.2 and after["model_status"] == "validated"


def test_thin_crop_gets_limited_data_caveat(client, seed_farm, bundle, monkeypatch):
    monkeypatch.setattr(main, "_bundle", {**bundle, "crop_rows": {"wheat": 200, "barley": 40}})
    f = seed_farm(crop="barley")
    caveats = _predict(client, f).json()["caveats"]
    assert any("Limited training data - 40 rows for barley" in c for c in caveats)


def test_predict_writes_one_prediction_row(client, fake_db, seed_farm):
    f = seed_farm()
    _predict(client, f)
    assert len(fake_db.rows("predictions")) == 1


def test_opening_farms_list_creates_no_prediction_rows(client, fake_db, seed_farm):
    """Audit finding 4: the Farms page loads each card through a read-only route."""
    farms = [seed_farm(), seed_farm(crop="rice")]
    client.get(f"/farms/{farms[0]['id']}/predict", headers=bearer(FARMER_A))   # one real run
    before = len(fake_db.rows("predictions"))
    src = (ROOT / "frontend/src/pages/FarmsPage.jsx").read_text(encoding="utf-8")
    assert "'/summary'" in src and "'/predict'" not in src
    for f in farms:                       # what useFarmSummaries does on mount
        r = client.get(f"/farms/{f['id']}/summary", headers=bearer(FARMER_A))
        assert r.status_code == 200
    assert len(fake_db.rows("predictions")) == before


def test_summary_returns_latest_stored_prediction(client, seed_farm):
    f = seed_farm()
    none = client.get(f"/farms/{f['id']}/summary", headers=bearer(FARMER_A)).json()
    assert none["predicted_yield"] is None and none["growth"]["stage"]
    p = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A)).json()
    s = client.get(f"/farms/{f['id']}/summary", headers=bearer(FARMER_A)).json()
    assert s["predicted_yield"] == p["predicted_yield"] and s["unit"] == "t/ha"
    assert isinstance(s["alerts"], list)
