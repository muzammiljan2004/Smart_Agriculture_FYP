"""Each external dependency failing; the core flow survives or says why."""
from app import research
from tests.support.fakes import FARMER_A, bearer


def test_everything_down_prediction_still_served(client, fake_ee, fake_meteo, fake_smtp,
                                                 seed_farm, monkeypatch):
    """Stored imagery + model are enough: EE, Open-Meteo and SMTP all failing must
    not stop a prediction from what is already in the database."""
    monkeypatch.setenv("GMAIL_USER", "x@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-only")
    fake_ee.mode, fake_meteo.mode, fake_smtp.mode = "timeout", "down", "down"
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200 and r.json()["predicted_yield"] > 0


def test_ee_down_stored_series_still_served(client, fake_ee, seed_farm):
    fake_ee.mode = "timeout"
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/timeseries", headers=bearer(FARMER_A))
    assert r.status_code == 200 and r.json()["count"] > 0


def test_restart_mid_job_marks_runs_failed(fake_db):
    """ml-service restarting mid-session: in-flight research jobs are reaped."""
    fake_db.tables["model_runs"] = [
        {"id": "a", "job_status": "running"}, {"id": "b", "job_status": "queued"},
        {"id": "c", "job_status": "completed"}]
    assert research.reap_stale() == 2
    st = {r["id"]: r["job_status"] for r in fake_db.rows("model_runs")}
    assert st == {"a": "failed", "b": "failed", "c": "completed"}
    assert all("restarted" in r.get("error_message", "")
               for r in fake_db.rows("model_runs") if r["id"] != "c")


def test_reap_stale_survives_db_outage(monkeypatch):
    def boom():
        raise ConnectionError("db down")
    monkeypatch.setattr(research, "db", boom)
    assert research.reap_stale() == 0


def test_alert_failure_does_not_block_prediction(client, seed_farm, monkeypatch):
    from app import alerts

    monkeypatch.setattr(alerts, "evaluate", lambda *a: 1 / 0)
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200 and r.json()["alerts"] == []


def test_masked_series_chunks_cover_the_window_exactly():
    """A drawn-boundary fetch is split into date chunks so no single Earth Engine
    request runs past the deadline; the chunks must tile the window exactly."""
    from app.fieldmask import date_chunks

    c = date_chunks("2026-02-01", "2026-12-07", days=45)
    assert c[0][0] == "2026-02-01" and c[-1][1] == "2026-12-07"
    assert all(a < b for a, b in c) and all(c[i][1] == c[i + 1][0] for i in range(len(c) - 1))
    assert date_chunks("2026-02-01", "2026-02-01") == []
