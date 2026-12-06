"""Shared fixtures. Every offline test runs with:

  * the network blocked at the socket layer (a test that tries to reach Earth
    Engine, Open-Meteo, Gmail or Supabase fails loudly instead of hanging);
  * app.main/alerts/research/accounts' `db` replaced by an in-memory FakeDB;
  * Earth Engine, Open-Meteo and SMTP replaced by scenario-switchable fakes;
  * a small real RandomForest bundle in place of the gitignored model.pkl.

Markers (registered in pytest.ini): offline, db, e2e, slow, known_defect.
Tests with no marker are treated as offline.
"""
import os
import socket

import pytest

from tests.support import fakes

# Live-project scripts. They are NOT collected: test_ownership and test_pipeline
# create users and farms in whatever SUPABASE_URL points at (the live project),
# and test_field_extraction calls real Earth Engine. Their coverage lives in
# tests/db/ (against TEST_SUPABASE_*) and tests/test_gee_live.py (opt-in).
collect_ignore = ["test_ownership.py", "test_pipeline.py", "test_field_extraction.py",
                  "quarantine",
                  # Script-style suites, still runnable with `python -m tests.X`.
                  # tests/test_legacy_checks.py runs every check in them as its
                  # own pytest case, so they are not collected directly.
                  "test_inference_vector.py", "test_lifecycle.py",
                  "test_harvest_cycles.py", "test_landsat.py",
                  "test_field_boundary.py", "test_temporal_landsat.py",
                  "test_research.py"]


def pytest_collection_modifyitems(config, items):
    for item in items:
        if not any(item.get_closest_marker(m) for m in ("db", "e2e")):
            item.add_marker(pytest.mark.offline)


# --------------------------------------------------------------- no network
class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _block_network(request, monkeypatch):
    if request.node.get_closest_marker("db") or request.node.get_closest_marker("e2e"):
        yield
        return

    def guard(self, address, *a, **k):
        # Loopback stays open: TestClient never uses sockets, but a test that
        # starts a local server legitimately does.
        host = address[0] if isinstance(address, tuple) else str(address)
        if host in ("127.0.0.1", "localhost", "::1"):
            return real_connect(self, address, *a, **k)
        raise NetworkBlocked(f"offline test tried to open a connection to {address}")

    real_connect = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", guard)
    yield


# --------------------------------------------------------------- app + fakes
@pytest.fixture
def fake_db(monkeypatch):
    from app import accounts, alerts, main, research

    db = fakes.FakeDB()
    for mod in (main, alerts, research, accounts):
        monkeypatch.setattr(mod, "db", db)
    return db


@pytest.fixture
def fake_ee(monkeypatch):
    from app import cropcheck, field, fieldmask, land

    ee = fakes.FakeEE()
    monkeypatch.setattr(field, "field_series", ee.field_series)
    monkeypatch.setattr(fieldmask, "masked_polygon_series", ee.masked_polygon_series)
    monkeypatch.setattr(land, "soil_profile", ee.soil_profile)
    monkeypatch.setattr(cropcheck, "run", ee.crop_check)
    return ee


@pytest.fixture
def fake_meteo(monkeypatch):
    from app import land, weather

    om = fakes.FakeOpenMeteo()
    monkeypatch.setattr(land, "climate_normals", om.climate_normals)
    monkeypatch.setattr(weather, "forecast", om.forecast)
    return om


@pytest.fixture
def fake_smtp(monkeypatch):
    from app import alerts

    fakes.FakeSMTP.sent, fakes.FakeSMTP.mode = [], "ok"
    monkeypatch.setattr(alerts.smtplib, "SMTP", fakes.FakeSMTP)
    for k in ("GMAIL_USER", "GMAIL_APP_PASSWORD", "ALERT_TO"):
        monkeypatch.delenv(k, raising=False)
    return fakes.FakeSMTP


@pytest.fixture
def bundle(monkeypatch):
    from app import main

    b = fakes.small_bundle()
    monkeypatch.setattr(main, "_bundle", b)
    return b


@pytest.fixture
def client(fake_db, fake_ee, fake_meteo, fake_smtp, bundle, monkeypatch):
    """TestClient over the real app with every external service faked.

    Used WITHOUT `with`, so the lifespan (which loads model.pkl from disk and
    reaps research jobs in the live DB) never runs; `bundle` supplies the model.
    """
    from fastapi.testclient import TestClient

    from app import main

    monkeypatch.setattr(main, "_crop_checks", {})
    return TestClient(main.app)


@pytest.fixture
def users():
    return fakes


@pytest.fixture
def seed_farm(fake_db):
    """Insert a farm (default: farmer A's wheat) with an in-season series."""
    def make(owner=fakes.FARMER_A, series=True, **kw):
        from datetime import date

        from app.growth import default_sowing_date

        kw.setdefault("planted", default_sowing_date(kw.get("crop", "wheat"),
                                                     date.today()).isoformat())
        f = fakes.farm(owner=owner, **kw)
        fake_db.tables.setdefault("farms", []).append(f)
        if series:
            from app import main

            season = main.current_season(f["crop_type"])
            w0, _ = main.season_window(f["crop_type"], season)
            start = max(w0, f["planting_date"] or w0)
            fake_db.tables.setdefault("satellite_features", []).extend(
                fakes.season_rows(f["id"], start))
        return f
    return make


@pytest.fixture
def known_defect():
    """Documentation helper: tests use @pytest.mark.xfail(strict=True, reason=...)
    plus @pytest.mark.known_defect so `-m known_defect` lists every open finding."""
    return None


def pytest_report_header(config):
    live = [k for k in ("TEST_SUPABASE_URL", "TEST_SUPABASE_ANON_KEY",
                        "TEST_SUPABASE_SERVICE_KEY") if os.environ.get(k)]
    return f"test supabase vars set: {', '.join(live) or 'none (db tests will skip)'}"
