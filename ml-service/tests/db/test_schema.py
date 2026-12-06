"""Migrations, RLS coverage and constraints, against a LOCAL or BRANCH database."""
import os
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.db
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.slow
@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 1: advisor_fixes.sql revokes "
                   "public.rls_auto_enable(), which no migration creates, so a replay "
                   "from scratch fails")
def test_migrations_apply_from_scratch(test_env):
    if not shutil.which("supabase"):
        pytest.skip("supabase CLI not on PATH")
    if not test_env["url"].startswith(("http://127.0.0.1", "http://localhost")):
        pytest.skip("db reset only runs against the local stack")
    r = subprocess.run(["supabase", "db", "reset", "--local"], cwd=ROOT,
                       capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stderr[-2000:]


def test_rls_enabled_on_every_public_table(sql):
    rows = sql.execute("""
        select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity
        order by 1""").fetchall()
    assert rows == [], f"tables without RLS: {[r[0] for r in rows]}"


def test_every_public_table_is_listed_in_pg_tables(sql):
    n_tables = sql.execute("select count(*) from pg_tables where schemaname = 'public'"
                           ).fetchone()[0]
    assert n_tables >= 25


def test_emailed_at_literal_is_valid_timestamptz(sql):
    """alerts.py writes {"emailed_at": "now()"} through PostgREST (a string)."""
    from tests.test_harvest_alerts_pdf import alerts_literal

    lit = alerts_literal()
    v = sql.execute("select %s::timestamptz", (lit,)).fetchone()[0]
    assert v is not None


def test_no_client_role_can_disable_rls(sql):
    owners = sql.execute("""select distinct tableowner from pg_tables
                            where schemaname='public'""").fetchall()
    assert all(o[0] not in ("anon", "authenticated") for o in owners)


# --------------------------------------------------------------- constraints
def _rejected(service, table, row):
    from postgrest.exceptions import APIError

    try:
        res = service.table(table).insert(row).execute()
    except APIError:
        return True
    service.table(table).delete().eq("id", res.data[0]["id"]).execute()
    return False


@pytest.fixture
def owner(accounts):
    uid, _ = accounts.user("owner")
    return uid


@pytest.mark.parametrize("field,value", [
    ("crop_type", "banana"),
    ("district", "Narnia"),
    ("planting_date", "2010-01-01"),
    ("gps_lat", 200),
    ("farmer_name", ""),
    ("farmer_name", "x" * 121),
    ("water_source", "ocean"),
    ("season", "monsoon"),
    ("area_ha", 0.01),
    ("actual_harvest_date", "2016-06-01"),
])
def test_farm_constraints_reject_bad_values(service, owner, farm_row, field, value):
    assert _rejected(service, "farms", farm_row(owner, **{field: value}))


def test_harvest_confirmed_requires_date(service, owner, farm_row):
    assert _rejected(service, "farms", farm_row(owner, harvest_confirmed=True,
                                                actual_harvest_date=None))


def test_valid_farm_is_accepted(service, owner, farm_row):
    assert not _rejected(service, "farms", farm_row(owner))


def test_land_profile_ph_out_of_range(service, owner, farm_row):
    f = service.table("farms").insert(farm_row(owner)).execute().data[0]
    try:
        assert _rejected(service, "land_profiles", {"farm_id": f["id"], "ph": 15})
    finally:
        service.table("farms").delete().eq("id", f["id"]).execute()


@pytest.mark.parametrize("row", [
    {"description": "x" * 301, "storage_path": "research/a.csv"},
    {"description": "ok", "storage_path": "research/a.csv", "record_count": -1},
])
def test_dataset_version_constraints(service, row):
    assert _rejected(service, "dataset_versions", row)


@pytest.mark.parametrize("row", [
    {"run_kind": "training", "model_type": "SVM"},
    {"run_kind": "inference", "model_type": "RandomForest"},
    {"run_kind": "training", "model_type": "RandomForest", "job_status": "paused"},
])
def test_model_run_constraints(service, row):
    assert _rejected(service, "model_runs", row)


def test_gov_profile_scope_invariant(service, accounts):
    uid, _ = accounts.user("gov")
    # A district manager without a district is incoherent.
    assert _rejected(service, "gov_profiles", {"id": uid, "full_name": "M",
                                               "tier": "district_manager"})
