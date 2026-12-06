"""Harvest confirmation, lifecycle, alerts, weather and the PDF report."""
from datetime import date, timedelta

import pytest

from app import alerts, main
from app.lifecycle import PHASES
from tests.support.fakes import FARMER_A, FARMER_B, bearer


# --------------------------------------------------------------- harvest
def _confirm(client, f, d, who=FARMER_A, harvested=True):
    return client.post(f"/farms/{f['id']}/harvest/confirm", headers=bearer(who),
                       json={"harvested": harvested, "actual_harvest_date": d})


def test_past_harvest_date_is_accepted(client, fake_db, seed_farm):
    f = seed_farm()
    d = (date.today() - timedelta(days=3)).isoformat()
    r = _confirm(client, f, d)
    assert r.status_code == 200
    row = fake_db.rows("farms")[0]
    assert row["harvest_confirmed"] is True and row["actual_harvest_date"] == d


def test_future_harvest_date_is_rejected(client, fake_db, seed_farm):
    f = seed_farm()
    r = _confirm(client, f, (date.today() + timedelta(days=5)).isoformat())
    assert r.status_code == 422 and "future" in r.json()["detail"]
    assert fake_db.rows("farms")[0]["harvest_confirmed"] is False


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="new finding N2: POST /harvest/confirm accepts an "
                   "actual_harvest_date earlier than the farm's planting_date")
def test_harvest_before_sowing_is_rejected(client, seed_farm):
    f = seed_farm(planted="2026-11-15")
    r = _confirm(client, f, "2026-10-01")
    assert r.status_code == 422


def test_unconfirming_clears_the_date(client, fake_db, seed_farm):
    f = seed_farm()
    _confirm(client, f, (date.today() - timedelta(days=3)).isoformat())
    r = _confirm(client, f, None, harvested=False)
    assert r.status_code == 200
    assert fake_db.rows("farms")[0]["actual_harvest_date"] is None


def test_foreign_farm_cannot_confirm(client, seed_farm):
    f = seed_farm(owner=FARMER_A)
    assert _confirm(client, f, "2026-04-01", who=FARMER_B).status_code == 403


def test_confirmed_harvest_short_circuits_detection(client, seed_farm):
    f = seed_farm(harvest_confirmed=True, actual_harvest_date="2026-04-20")
    r = client.get(f"/farms/{f['id']}/harvest", headers=bearer(FARMER_A))
    assert r.status_code == 200 and r.json()["status"] == "harvest_confirmed"


# --------------------------------------------------------------- lifecycle
def test_lifecycle_rising_canopy_is_growing(client, seed_farm):
    f = seed_farm()
    s = client.get(f"/farms/{f['id']}/lifecycle", headers=bearer(FARMER_A)).json()
    assert s["observed_phase"] in PHASES
    assert s["observed_phase"] not in ("bare", "cleared")
    assert s["fallow"]["is_fallow"] is False


def test_lifecycle_without_imagery_does_not_invent_a_phase(client, seed_farm):
    f = seed_farm(series=False)
    s = client.get(f"/farms/{f['id']}/lifecycle", headers=bearer(FARMER_A)).json()
    assert s["observations"] == 0
    assert s["emergence"]["detected"] is False


# --------------------------------------------------------------- alerts
def _with_high_district_average(fake_db, f, avg=9.0):
    fake_db.tables["district_yields"] = [
        {"district": f["district"], "crop_type": f["crop_type"], "season": s,
         "yield_t_ha": avg, "source": "PBS"} for s in ("2022-23", "2023-24")]


def test_low_yield_alert_is_created(client, fake_db, seed_farm):
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert any(a["type"] == "low_yield" for a in r.json()["alerts"])
    assert [a["type"] for a in fake_db.rows("alerts")] == ["low_yield"]


def test_repeated_predictions_do_not_duplicate_alerts(client, fake_db, seed_farm):
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    for _ in range(3):
        client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert len([a for a in fake_db.rows("alerts") if a["type"] == "low_yield"]) == 1


def test_alert_resolves_when_condition_clears(client, fake_db, seed_farm):
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    _with_high_district_average(fake_db, f, avg=0.5)
    client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert fake_db.rows("alerts")[0]["resolved"] is True


def test_smtp_not_configured_still_stores_alert(client, fake_db, fake_smtp, seed_farm):
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200
    row = fake_db.rows("alerts")[0]
    assert row["emailed_at"] is None and fake_smtp.sent == []


def test_smtp_down_still_stores_alert(client, fake_db, fake_smtp, seed_farm, monkeypatch):
    monkeypatch.setenv("GMAIL_USER", "x@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-only")
    monkeypatch.setenv("ALERT_TO", "y@example.invalid")
    fake_smtp.mode = "down"
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert fake_db.rows("alerts")[0]["emailed_at"] is None


def test_smtp_ok_sends_once_and_stamps(client, fake_db, fake_smtp, seed_farm, monkeypatch):
    monkeypatch.setenv("GMAIL_USER", "x@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-only")
    monkeypatch.setenv("ALERT_TO", "y@example.invalid")
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    for _ in range(2):
        client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert len(fake_smtp.sent) == 1
    assert fake_db.rows("alerts")[0]["emailed_at"] is not None


def test_emailed_at_value_written(client, fake_db, fake_smtp, seed_farm, monkeypatch):
    """Records the literal alerts.py writes. Whether Postgres accepts it as a
    timestamptz is asserted against a real database in tests/db/test_schema.py
    (test_emailed_at_literal_is_valid_timestamptz)."""
    monkeypatch.setenv("GMAIL_USER", "x@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-only")
    monkeypatch.setenv("ALERT_TO", "y@example.invalid")
    f = seed_farm()
    _with_high_district_average(fake_db, f)
    client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert fake_db.rows("alerts")[0]["emailed_at"] == alerts_literal()


def alerts_literal():
    import inspect
    import re

    src = inspect.getsource(alerts.sync)
    return re.search(r'"emailed_at":\s*"([^"]+)"', src).group(1)


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 19: alert email still says 'running "
                   "on a synthetic model' although the served model is trained on PBS data")
def test_alert_email_text_is_not_stale():
    import inspect

    assert "synthetic model" not in inspect.getsource(alerts.send_email)


# --------------------------------------------------------------- weather
def test_open_meteo_down_does_not_break_prediction(client, fake_meteo, seed_farm):
    fake_meteo.mode = "down"
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="new finding N1 (same root cause): an Open-Meteo "
                   "outage while building the land profile escapes /suitability as a 500")
def test_open_meteo_down_suitability_is_readable(client, fake_meteo, seed_farm):
    from fastapi.testclient import TestClient

    fake_meteo.mode = "down"
    f = seed_farm()
    r = TestClient(main.app, raise_server_exceptions=False).get(
        f"/farms/{f['id']}/suitability", headers=bearer(FARMER_A))
    assert r.status_code in (200, 503) and r.json().get("detail", "x")


# --------------------------------------------------------------- PDF
def test_pdf_renders_for_farm_with_prediction(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/report", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-" and len(r.content) > 1000
    assert "attachment" in r.headers["content-disposition"]


def test_pdf_without_prediction_is_clear_error(client, seed_farm):
    f = seed_farm(series=False)
    r = client.get(f"/farms/{f['id']}/report", headers=bearer(FARMER_A))
    assert r.status_code == 404 and "imagery" in r.json()["detail"]


def test_pdf_filename_is_sanitised(client, seed_farm):
    f = seed_farm(farmer_name='../../etc/<script>"x')
    r = client.get(f"/farms/{f['id']}/report", headers=bearer(FARMER_A))
    cd = r.headers["content-disposition"]
    assert ".." not in cd.split("filename=")[1].replace("-yield-report.pdf", "")
    assert "<" not in cd and "/" not in cd.split("filename=")[1]
