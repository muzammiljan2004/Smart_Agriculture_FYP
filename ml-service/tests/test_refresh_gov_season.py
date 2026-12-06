"""scripts/refresh_gov_season.py, offline: Earth Engine and the database faked."""
import sys
from datetime import date

import pytest

from scripts import refresh_gov_season as rg
from scripts import seed_gov_portal as seed


# --------------------------------------------------------------- rules
def test_window_not_open_long_enough_is_skipped():
    # Wheat 2026-27 window opens 2026-12-01; on 7 Dec only 6 days have passed.
    assert rg.window_plan("wheat", "2026-27", date(2026, 12, 7)) is None


def test_finished_window_is_complete():
    a, end, cov = rg.window_plan("rice", "2026-27", date(2026, 12, 7))
    assert (a, end, cov) == (date(2026, 6, 15), date(2026, 10, 15), 1.0)


def test_partial_window_coverage():
    a, end, cov = rg.window_plan("wheat", "2026-27", date(2027, 2, 1))
    assert end == date(2027, 2, 1) and 0.5 < cov < 0.7


def test_lead_days_to_expected_harvest():
    # wheat sown 15 Nov + 150 days = 14 Apr 2027
    assert rg.expected_harvest("wheat", "2026-27") == date(2027, 4, 14)
    assert rg.lead_days("wheat", "2026-27", date(2027, 2, 1)) == 72
    assert rg.lead_days("rice", "2026-27", date(2026, 10, 15)) == 8   # 25 Jun + 120 = 23 Oct


def test_history_uses_only_earlier_seasons():
    training = [{"district": "Okara", "crop_type": "rice", "season": s, "ndvi": "0.5"}
                for s in ("2022-23", "2023-24", "2024-25")]
    cached = [{"district": "Okara", "crop_type": "rice", "season": "2025-26", "ndvi": "0.4",
               "coverage": "1.0"},
              {"district": "Okara", "crop_type": "rice", "season": "2026-27", "ndvi": "0.1",
               "coverage": "1.0"}]
    h = rg.history_ndvi("2026-27", training, cached)[("Okara", "rice")]
    assert [s for s, _ in h] == ["2022-23", "2023-24", "2024-25", "2025-26"]


def test_partial_cached_season_is_not_history():
    cached = [{"district": "Okara", "crop_type": "wheat", "season": "2025-26", "ndvi": "0.3",
               "coverage": "0.4"}]
    assert rg.history_ndvi("2026-27", [], cached) == {}


def test_predictions_use_the_model_and_refuse_untrained_crops():
    from tests.support.fakes import small_bundle

    b = {**small_bundle(), "trained_crops": ["wheat", "rice"]}
    idx = {"ndvi": .6, "evi": .4, "ndwi": .2, "savi": .4, "nbr": .3}
    rows = rg.predict_rows(b, [({"m": 1}, idx, "rice"), ({"m": 2}, idx, "barley"),
                               ({"m": 3}, {**idx, "ndvi": None}, "wheat")])
    assert [r["m"] for r in rows] == [1]
    assert rows[0]["ci_low"] <= rows[0]["predicted_yield"] <= rows[0]["ci_high"]


# --------------------------------------------------------------- end to end
@pytest.fixture
def wired(monkeypatch, tmp_path):
    from tests.support.fakes import small_bundle

    dims = {"gov_districts": [{"name": "Okara", "id": "d1"}, {"name": "Kasur", "id": "d2"}],
            "gov_crops": [{"name": "rice", "id": "c-rice"}, {"name": "wheat", "id": "c-wheat"}],
            "gov_seasons": [{"label": "2025-26", "id": "s25"}, {"label": "2026-27", "id": "s26"}]}
    writes, requests, fetches = {}, [], []
    monkeypatch.setattr(seed, "require_env", lambda: None)
    monkeypatch.setattr(seed, "select", lambda t, q="": dims[t])
    monkeypatch.setattr(seed, "upsert",
                        lambda t, rows, c, dry_run=False: writes.setdefault(t, []).extend(
                            [] if dry_run else rows))
    monkeypatch.setattr(seed, "_req", lambda *a, **k: requests.append(a) or ([], None))
    monkeypatch.setattr(rg, "CACHE", tmp_path / "cache.csv")
    monkeypatch.setattr(rg.joblib, "load", lambda p: {**small_bundle(),
                                                      "trained_crops": ["rice", "wheat"]})

    # Okara rice collapses in 2026-27; Kasur stays normal.
    def fetch(dist, crop, start, end):
        fetches.append((dist, crop))
        v = 0.20 if dist == "Okara" else 0.55
        return {"ndvi": v, "evi": v * .7, "ndwi": .1, "savi": v * .6, "nbr": .3,
                "n_images": 30}, 100
    monkeypatch.setattr(rg, "fetch", fetch)
    return writes, requests, fetches


def _run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["refresh_gov_season", *args])
    rg.main()


def test_end_to_end_current_season(monkeypatch, wired):
    writes, requests, fetches = wired
    _run(monkeypatch, "--season", "2026-27", "--today", "2026-12-07")
    # Wheat's window has not been open 21 days: rice only.
    assert sorted(fetches) == [("Kasur", "rice"), ("Okara", "rice")]
    assert len(writes["gov_satellite_indices"]) == 2
    preds = writes["gov_yield_predictions"]
    assert len(preds) == 2 and all(p["evaluation"] == "out_of_sample" for p in preds)
    assert all("in-season" not in p["model_used"] for p in preds)     # window complete
    post = [r for r in requests if r[0] == "POST"]
    alerts = post[0][2] if post else []
    okara = [x for x in alerts if x["district_id"] == "d1"]
    assert okara and okara[0]["alert_type"] == "drought"             # 0.20 vs ~0.5 history
    assert not [x for x in alerts if x["district_id"] == "d2"]


def test_rerun_reuses_cache(monkeypatch, wired):
    _, _, fetches = wired
    _run(monkeypatch, "--season", "2026-27", "--today", "2026-12-07", "--dry-run")
    n = len(fetches)
    _run(monkeypatch, "--season", "2026-27", "--today", "2026-12-07", "--dry-run")
    assert len(fetches) == n


def test_dry_run_writes_nothing(monkeypatch, wired):
    writes, requests, _ = wired
    _run(monkeypatch, "--season", "2026-27", "--today", "2026-12-07", "--dry-run")
    assert all(v == [] for v in writes.values()) and requests == []


def test_partial_window_forecast_is_labelled_and_never_alerts(monkeypatch, wired):
    writes, requests, _ = wired
    _run(monkeypatch, "--season", "2026-27", "--today", "2027-02-10", "--crops", "wheat")
    preds = writes["gov_yield_predictions"]
    assert preds and all("in-season" in p["model_used"] for p in preds)
    assert all(p["lead_days"] > 0 for p in preds)
    assert not [r for r in requests if r[0] == "POST"]               # no partial-window alert


def test_low_coverage_holds_forecast_back(monkeypatch, wired):
    writes, _, _ = wired
    _run(monkeypatch, "--season", "2026-27", "--today", "2027-01-05", "--crops", "wheat")
    assert writes.get("gov_satellite_indices")
    assert not writes.get("gov_yield_predictions")


def test_unknown_season_refuses(monkeypatch, wired):
    with pytest.raises(SystemExit, match="Apply"):
        _run(monkeypatch, "--season", "2027-28")


def test_seed_latest_season_ignores_seasons_without_rows():
    """Adding 2025-26/2026-27 to gov_seasons must not change what the seed
    script treats as latest (it would find no rows and drop every alert)."""
    import inspect

    src = inspect.getsource(seed.main)
    assert 'max({r["season"] for r in rows' in src
