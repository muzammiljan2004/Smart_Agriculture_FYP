"""The real FastAPI app with every external service faked, served on localhost.

    python -m tests.support.mock_server --port 8799 --farms 50

Used by the load test (tests/load/). Patches the same seams as the pytest
fixtures: FakeDB for Supabase, FakeEE, FakeOpenMeteo, FakeSMTP, and the small
RandomForest bundle. Seeds N wheat farms owned by FARMER_A with an in-season
series; tokens are tests.support.fakes.bearer(FARMER_A).
"""
import argparse


def build(n_farms=50):
    from app import accounts, alerts, cropcheck, field, fieldmask, land, main, research, weather
    from tests.support import fakes

    db, ee, om = fakes.FakeDB(), fakes.FakeEE(), fakes.FakeOpenMeteo()
    for mod in (main, alerts, research, accounts):
        mod.db = db
    field.field_series = ee.field_series
    fieldmask.masked_polygon_series = ee.masked_polygon_series
    land.soil_profile = ee.soil_profile
    land.climate_normals = om.climate_normals
    weather.forecast = om.forecast
    cropcheck.run = ee.crop_check
    alerts.smtplib.SMTP = fakes.FakeSMTP
    main._bundle = fakes.small_bundle()

    from datetime import date

    from app.growth import default_sowing_date

    ids = []
    for _ in range(n_farms):
        f = fakes.farm(planted=default_sowing_date("wheat", date.today()).isoformat())
        db.tables.setdefault("farms", []).append(f)
        w0, _w1 = main.season_window("wheat", main.current_season("wheat"))
        db.tables.setdefault("satellite_features", []).extend(fakes.season_rows(f["id"], w0))
        ids.append(f["id"])
    return main.app, ids, db


def main_cli():
    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--farms", type=int, default=50)
    a = ap.parse_args()
    app, ids, _ = build(a.farms)
    print("farm ids:", ",".join(ids[:3]), "...")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main_cli()
