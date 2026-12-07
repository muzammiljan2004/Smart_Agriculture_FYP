"""Authentication, ownership, request validation and CORS for every route.

Offline: FakeDB stands in for Supabase (including auth.get_user), and Earth
Engine / Open-Meteo / SMTP are faked by the `client` fixture.
"""
import pytest

from tests.support.fakes import (EXPIRED_TOKEN, FARMER_A, FARMER_B, RES_READONLY,
                                 bearer)

# (method, path template, json body). Every route that takes a farm id.
FARM_ROUTES = [
    ("get", "/farms/{id}/predict", None),
    ("get", "/farms/{id}/suitability", None),
    ("get", "/farms/{id}/crop-check", None),
    ("get", "/farms/{id}/report", None),
    ("get", "/farms/{id}/timeseries", None),
    ("get", "/farms/{id}/landsat", None),
    ("get", "/farms/{id}/mask-preview", None),
    ("get", "/farms/{id}/harvest", None),
    ("post", "/farms/{id}/harvest/confirm", {"harvested": True,
                                             "actual_harvest_date": "2026-04-20"}),
    ("get", "/farms/{id}/lifecycle", None),
    ("get", "/farms/{id}/summary", None),
]
OTHER_AUTHED = [
    ("get", "/farms", None),
    ("post", "/predict", {"ndvi": .6, "evi": .4, "ndwi": .2, "savi": .4, "nbr": .3}),
    ("post", "/research/runs/{id}/start", None),
    ("post", "/gov/accounts", {}),
    ("post", "/research/accounts", {}),
]


def _call(client, method, path, body, headers=None):
    fn = getattr(client, method)
    return fn(path, json=body, headers=headers or {}) if method == "post" else \
        fn(path, headers=headers or {})


ALL = FARM_ROUTES + OTHER_AUTHED


@pytest.mark.parametrize("method,path,body", ALL, ids=[p for _, p, _ in ALL])
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Token abc"}, {"Authorization": "Bearer "},
    {"Authorization": "Bearer not-a-real-token"},
    {"Authorization": f"Bearer {EXPIRED_TOKEN}"},
], ids=["none", "wrong-scheme", "empty", "bad", "expired"])
def test_no_or_bad_token_is_401(client, seed_farm, method, path, body, headers):
    f = seed_farm()
    r = _call(client, method, path.format(id=f["id"]), body, headers)
    assert r.status_code == 401, r.text
    assert "detail" in r.json()


def test_auth_service_down_is_401_not_500(client, fake_db, seed_farm):
    f = seed_farm()
    fake_db.auth_down = True
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 401


@pytest.mark.parametrize("method,path,body", FARM_ROUTES, ids=[p for _, p, _ in FARM_ROUTES])
def test_other_users_farm_is_refused(client, seed_farm, method, path, body):
    f = seed_farm(owner=FARMER_A)
    r = _call(client, method, path.format(id=f["id"]), body, bearer(FARMER_B))
    assert r.status_code in (403, 404), r.text


@pytest.mark.parametrize("method,path,body", FARM_ROUTES, ids=[p for _, p, _ in FARM_ROUTES])
def test_unknown_farm_is_404(client, method, path, body):
    r = _call(client, method, path.format(id="00000000-0000-4000-8000-000000000999"),
              body, bearer(FARMER_A))
    assert r.status_code == 404


def test_foreign_harvest_confirm_writes_nothing(client, fake_db, seed_farm):
    f = seed_farm(owner=FARMER_A)
    client.post(f"/farms/{f['id']}/harvest/confirm", headers=bearer(FARMER_B),
                json={"harvested": True, "actual_harvest_date": "2026-04-20"})
    assert fake_db.rows("farms")[0]["harvest_confirmed"] is False


# --------------------------------------------------------------- shapes
def test_health_shape(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert {"status", "model", "trained_crops", "training_rows"} <= r.json().keys()


def test_list_farms_returns_only_own(client, seed_farm):
    a = seed_farm(owner=FARMER_A, series=False)
    seed_farm(owner=FARMER_B, series=False)
    r = client.get("/farms", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert [x["id"] for x in r.json()] == [a["id"]]


def test_predict_shape(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/predict", headers=bearer(FARMER_A))
    assert r.status_code == 200, r.text
    body = r.json()
    for k in ("predicted_yield", "confidence_interval", "unit", "model_used",
              "crop_type", "model_status", "caveats"):
        assert k in body


def test_timeseries_shape(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/timeseries", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert {"farm_id", "count", "series", "feature_geometry"} <= r.json().keys()


def test_suitability_shape(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/suitability", headers=bearer(FARMER_A))
    assert r.status_code == 200, r.text
    assert {"results", "land", "current_crop"} <= r.json().keys()


def test_crop_check_shape(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/crop-check", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert {"status", "headline", "farm_id"} <= r.json().keys()


def test_harvest_and_lifecycle_shape(client, seed_farm):
    f = seed_farm()
    h = client.get(f"/farms/{f['id']}/harvest", headers=bearer(FARMER_A))
    lc = client.get(f"/farms/{f['id']}/lifecycle", headers=bearer(FARMER_A))
    assert h.status_code == 200 and "status" in h.json()
    assert lc.status_code == 200 and "observed_phase" in lc.json()


def test_landsat_shape(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/landsat", headers=bearer(FARMER_A))
    assert r.status_code == 200
    assert {"series", "merged_ndvi", "count"} <= r.json().keys()


def test_mask_preview_point_farm_is_readable_404(client, seed_farm):
    f = seed_farm()
    r = client.get(f"/farms/{f['id']}/mask-preview", headers=bearer(FARMER_A))
    assert r.status_code == 404 and "boundary" in r.json()["detail"]


# --------------------------------------------------------------- validation
@pytest.mark.parametrize("payload", [
    {"harvested": True},                                       # missing date
    {"harvested": "sometimes", "actual_harvest_date": "2026-04-01"},   # wrong type
    {"harvested": True, "actual_harvest_date": "not-a-date"},
    {"harvested": True, "actual_harvest_date": 20260401},
])
def test_harvest_confirm_bad_input_is_readable_422(client, seed_farm, payload):
    f = seed_farm()
    r = client.post(f"/farms/{f['id']}/harvest/confirm", headers=bearer(FARMER_A),
                    json=payload)
    assert r.status_code == 422
    assert r.json()["detail"]


def test_malformed_json_is_422(client, seed_farm):
    f = seed_farm()
    r = client.post(f"/farms/{f['id']}/harvest/confirm",
                    headers={**bearer(FARMER_A), "Content-Type": "application/json"},
                    content=b"{not json")
    assert r.status_code == 422


@pytest.mark.parametrize("payload", [
    {}, {"ndvi": 0.5}, {"ndvi": "high", "evi": 0.3, "ndwi": 0.1, "savi": 0.3, "nbr": 0.2},
    {"ndvi": 5, "evi": 0.3, "ndwi": 0.1, "savi": 0.3, "nbr": 0.2},       # out of range
])
def test_predict_body_validation(client, payload):
    r = client.post("/predict", json=payload, headers=bearer(FARMER_A))
    assert r.status_code == 422


def test_oversized_dataset_upload_is_413(client, fake_db):
    fake_db.tables["research_profiles"] = [{"id": RES_READONLY, "tier": "researcher",
                                            "can_run_models": True,
                                            "can_train_models": True, "status": "active"}]
    big = b"date,ndvi,evi,ndwi,savi,nbr,actual_yield\n" + b"x" * (33 * 1024 * 1024)
    r = client.post("/research/datasets", headers=bearer(RES_READONLY),
                    files={"file": ("big.csv", big, "text/csv")},
                    data={"description": "too big"})
    assert r.status_code == 413


def test_oversized_description_is_422(client, fake_db):
    fake_db.tables["research_profiles"] = [{"id": RES_READONLY, "tier": "researcher",
                                            "can_run_models": True,
                                            "can_train_models": True, "status": "active"}]
    r = client.post("/research/datasets", headers=bearer(RES_READONLY),
                    files={"file": ("a.csv", b"date\n", "text/csv")},
                    data={"description": "d" * 301})
    assert r.status_code == 422 and "300" in r.json()["detail"]


# --------------------------------------------------------------- CORS
def test_cors_allowed_origin(client):
    r = client.options("/health", headers={"Origin": "http://localhost:5173",
                                           "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_cors_disallowed_origin(client):
    r = client.options("/health", headers={"Origin": "https://evil.example",
                                           "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") is None


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 2: CORS allows only "
                   "http://localhost:5173, so a deployed frontend origin is refused")
def test_cors_deployed_origin_configurable(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://smart-agri.example")
    r = client.options("/health", headers={"Origin": "https://smart-agri.example",
                                           "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") == "https://smart-agri.example"


# --------------------------------------------------------------- Earth Engine failures
@pytest.mark.parametrize("mode,status", [("timeout", 504), ("auth", 503), ("empty", 404),
                                         ("cloudy", 404)])
def test_imagery_refresh_failures_are_readable(client, seed_farm, fake_ee, mode, status):
    f = seed_farm()
    fake_ee.mode = mode
    r = client.get(f"/farms/{f['id']}/timeseries?refresh=true", headers=bearer(FARMER_A))
    assert r.status_code == status
    assert isinstance(r.json()["detail"], str) and r.json()["detail"]
    if mode == "timeout":
        assert "check your internet connection" in r.json()["detail"].lower()


@pytest.mark.parametrize("mode,status", [("timeout", 504), ("auth", 503)])
def test_crop_check_ee_failure_is_readable(client, seed_farm, fake_ee, mode, status):
    f = seed_farm()
    fake_ee.mode = mode
    r = client.get(f"/farms/{f['id']}/crop-check", headers=bearer(FARMER_A))
    assert r.status_code == status and "Earth Engine unavailable" not in r.json()["detail"]


@pytest.mark.parametrize("mode,status", [("timeout", 504), ("auth", 503)])
def test_suitability_ee_down_is_readable(client, seed_farm, fake_ee, mode, status):
    from fastapi.testclient import TestClient

    from app import main

    f = seed_farm()
    fake_ee.mode = mode
    r = TestClient(main.app, raise_server_exceptions=False).get(
        f"/farms/{f['id']}/suitability", headers=bearer(FARMER_A))
    assert r.status_code == status and r.json().get("detail")


@pytest.mark.parametrize("err,status,words", [
    ("timeout", 504, "check your internet connection"),
    ("quota", 503, "quota is limited"),
    ("busy", 503, "another satellite request"),
    ("offline", 503, "could not reach"),
])
def test_ee_errors_become_actionable_messages(err, status, words):
    from app import gee, main

    e = {"timeout": TimeoutError("no response after 45s wall clock"),
         "quota": RuntimeError("Too Many Requests: Exceeded Earth Engine concurrency limit"),
         "busy": gee.EEBusy("another satellite request is still running"),
         "offline": ConnectionError("Failed to establish a new connection")}[err]
    h = main.ee_error(e)
    assert h.status_code == status and words in h.detail.lower()


def test_ee_lock_wait_is_bounded(monkeypatch):
    """A stuck call holding the line must turn the next one into EEBusy quickly,
    not leave it queued for minutes."""
    from app import gee

    monkeypatch.setattr(gee, "INTERACTIVE", True)
    monkeypatch.setattr(gee, "INTERACTIVE_TIMEOUT_SECONDS", 1)
    gee._EE_LOCK.acquire()
    try:
        with pytest.raises(gee.EEBusy):
            gee.with_retry(lambda: 1)
    finally:
        gee._EE_LOCK.release()
    assert gee.with_retry(lambda: 2) == 2


def test_gee_deadline_does_not_hang():
    """with_retry + _call_with_deadline give up on a blocking call."""
    import time

    from app import gee

    t = time.time()
    with pytest.raises(TimeoutError):
        gee._call_with_deadline(lambda: time.sleep(5), 0.3)
    assert time.time() - t < 3


# --------------------------------------------------------------- open endpoint
def test_post_predict_requires_login(client):
    r = client.post("/predict", json={"ndvi": 0.6, "evi": 0.4, "ndwi": 0.2,
                                      "savi": 0.4, "nbr": 0.3, "crop_type": "wheat"})
    assert r.status_code == 401
