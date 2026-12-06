"""Row-level security, as each kind of account. LOCAL OR BRANCH ONLY.

"Denied" means PostgREST raised or the call touched no rows -- both are how
RLS refuses (a hidden row is filtered, an illegal insert raises).
"""
from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.db

FARMER_TABLES = ["farms", "satellite_features", "predictions", "alerts", "land_profiles",
                 "landsat_observations", "field_mask_previews"]
GOV_TABLES = ["gov_profiles", "gov_field_surveys", "gov_risk_alerts",
              "gov_subsidy_recommendations", "gov_datasets", "gov_yield_predictions"]
RESEARCH_TABLES = ["research_profiles", "dataset_versions", "model_runs",
                   "model_run_logs", "benchmark_references"]


# --------------------------------------------------------------- fixtures
@pytest.fixture
def farmers(accounts, service, farm_row):
    a_id, a = accounts.user("farmerA")
    b_id, b = accounts.user("farmerB")
    farm = a.table("farms").insert(farm_row()).execute().data[0]
    return {"a_id": a_id, "a": a, "b_id": b_id, "b": b, "farm": farm}


def _ref(service, table, name_col="name", value=None):
    q = service.table(table).select("id")
    if value:
        q = q.eq(name_col, value)
    return q.limit(1).execute().data[0]["id"]


@pytest.fixture
def gov(accounts, service):
    d_own = _ref(service, "gov_districts", value="Okara")
    d_other = _ref(service, "gov_districts", value="Attock")
    out = {"d_own": d_own, "d_other": d_other,
           "crop": _ref(service, "gov_crops"), "season": _ref(service, "gov_seasons")}
    for label, tier, district, designation in [
        ("super", "super_admin", None, None),
        ("manager", "district_manager", d_own, None),
        ("manager_other", "district_manager", d_other, None),
        ("officer", "employee", d_own, "agriculture_officer"),
        ("analyst", "employee", d_own, "analyst"),
    ]:
        uid, c = accounts.user(label)
        service.table("gov_profiles").insert({
            "id": uid, "full_name": label, "tier": tier, "district_id": district,
            "designation": designation}).execute()
        out[label] = c
        out[label + "_id"] = uid
    return out


@pytest.fixture
def survey(gov, service):
    return service.table("gov_field_surveys").insert({
        "officer_id": gov["officer_id"], "district_id": gov["d_own"],
        "crop_id": gov["crop"], "season_id": gov["season"], "survey_type": "yield_cut",
        "verified_yield": 3.1}).execute().data[0]


@pytest.fixture
def research(accounts, service):
    out = {}
    for label, tier, run, train in [("lead", "research_lead", True, True),
                                    ("trainer", "researcher", True, True),
                                    ("runner", "researcher", True, False),
                                    ("viewer", "researcher", False, False)]:
        uid, c = accounts.user(label)
        service.table("research_profiles").insert({
            "id": uid, "full_name": label, "tier": tier,
            "can_run_models": run, "can_train_models": train}).execute()
        out[label], out[label + "_id"] = c, uid
    out["dataset"] = service.table("dataset_versions").insert({
        "description": "rls fixture", "storage_path": "research/x.csv",
        "schema_validated": True, "uploaded_by": out["trainer_id"]}).execute().data[0]
    return out


# --------------------------------------------------------------- anon
@pytest.mark.parametrize("table", FARMER_TABLES + GOV_TABLES + RESEARCH_TABLES)
def test_anon_reads_nothing(accounts, is_denied, table):
    assert is_denied(lambda: accounts.anon().table(table).select("*").limit(1).execute())


def test_anon_cannot_insert_farm(accounts, is_denied, farm_row):
    assert is_denied(lambda: accounts.anon().table("farms").insert(farm_row()).execute())


# --------------------------------------------------------------- farmer A vs B
def test_owner_reads_own_farm(farmers):
    rows = farmers["a"].table("farms").select("id").execute().data
    assert [r["id"] for r in rows] == [farmers["farm"]["id"]]


def test_other_farmer_cannot_read(farmers):
    assert farmers["b"].table("farms").select("id").eq(
        "id", farmers["farm"]["id"]).execute().data == []


def test_other_farmer_cannot_update(farmers, is_denied):
    assert is_denied(lambda: farmers["b"].table("farms").update({"farmer_name": "x"})
                     .eq("id", farmers["farm"]["id"]).execute())


def test_other_farmer_cannot_delete(farmers, is_denied, service):
    assert is_denied(lambda: farmers["b"].table("farms").delete()
                     .eq("id", farmers["farm"]["id"]).execute())
    assert service.table("farms").select("id").eq("id", farmers["farm"]["id"]) \
        .execute().data


def test_farmer_cannot_create_farm_for_someone_else(farmers, is_denied, farm_row):
    assert is_denied(lambda: farmers["b"].table("farms")
                     .insert(farm_row(owner_id=farmers["a_id"])).execute())


@pytest.mark.parametrize("table,row", [
    ("predictions", {"predicted_yield": 9.9, "model_used": "fake"}),
    ("satellite_features", {"date": "2026-01-01", "ndvi": 0.9}),
    ("alerts", {"type": "low_yield", "message": "x", "severity": "warning"}),
])
def test_farmer_cannot_write_service_tables(farmers, is_denied, table, row):
    assert is_denied(lambda: farmers["a"].table(table)
                     .insert({"farm_id": farmers["farm"]["id"], **row}).execute())


def test_other_farmer_cannot_read_predictions(farmers, service):
    service.table("predictions").insert({"farm_id": farmers["farm"]["id"],
                                         "predicted_yield": 3.0,
                                         "model_used": "t"}).execute()
    assert farmers["b"].table("predictions").select("*").execute().data == []
    assert farmers["a"].table("predictions").select("*").execute().data


@pytest.mark.parametrize("table", GOV_TABLES + RESEARCH_TABLES)
def test_farmer_cannot_read_portal_tables(farmers, is_denied, table):
    assert is_denied(lambda: farmers["a"].table(table).select("*").limit(1).execute())


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 17: the farms UPDATE policy lets a "
                   "farmer set harvest_confirmed and a future actual_harvest_date "
                   "directly, bypassing POST /harvest/confirm's checks")
def test_farmer_cannot_set_future_harvest_directly(farmers, is_denied):
    future = (date.today() + timedelta(days=60)).isoformat()
    assert is_denied(lambda: farmers["a"].table("farms").update(
        {"harvest_confirmed": True, "actual_harvest_date": future})
        .eq("id", farmers["farm"]["id"]).execute())


# --------------------------------------------------------------- government
def test_super_admin_reads_all_profiles(gov):
    ids = {r["id"] for r in gov["super"].table("gov_profiles").select("id").execute().data}
    assert {gov["manager_id"], gov["manager_other_id"], gov["officer_id"]} <= ids


def test_manager_does_not_see_other_district_profiles(gov):
    ids = {r["id"] for r in gov["manager"].table("gov_profiles").select("id").execute().data}
    assert gov["officer_id"] in ids and gov["manager_other_id"] not in ids


def test_officer_submits_survey_in_own_district(gov):
    row = gov["officer"].table("gov_field_surveys").insert({
        "officer_id": gov["officer_id"], "district_id": gov["d_own"],
        "crop_id": gov["crop"], "season_id": gov["season"],
        "survey_type": "sowing_date"}).execute().data
    assert row and row[0]["status"] == "pending"


def test_officer_cannot_submit_in_other_district(gov, is_denied):
    assert is_denied(lambda: gov["officer"].table("gov_field_surveys").insert({
        "officer_id": gov["officer_id"], "district_id": gov["d_other"],
        "crop_id": gov["crop"], "season_id": gov["season"],
        "survey_type": "sowing_date"}).execute())


def test_officer_cannot_submit_as_someone_else(gov, is_denied):
    assert is_denied(lambda: gov["officer"].table("gov_field_surveys").insert({
        "officer_id": gov["manager_id"], "district_id": gov["d_own"],
        "crop_id": gov["crop"], "season_id": gov["season"],
        "survey_type": "sowing_date"}).execute())


def test_analyst_cannot_submit_survey(gov, is_denied):
    assert is_denied(lambda: gov["analyst"].table("gov_field_surveys").insert({
        "officer_id": gov["analyst_id"], "district_id": gov["d_own"],
        "crop_id": gov["crop"], "season_id": gov["season"],
        "survey_type": "sowing_date"}).execute())


def test_manager_verifies_survey_in_scope(gov, survey):
    rows = gov["manager"].table("gov_field_surveys").update({
        "status": "verified", "reviewed_by": gov["manager_id"],
        "reviewed_at": "2026-12-01T00:00:00Z"}).eq("id", survey["id"]).execute().data
    assert rows and rows[0]["status"] == "verified"


def test_other_district_manager_cannot_verify(gov, survey, is_denied):
    assert is_denied(lambda: gov["manager_other"].table("gov_field_surveys").update({
        "status": "verified", "reviewed_by": gov["manager_other_id"]})
        .eq("id", survey["id"]).execute())


def test_employee_cannot_verify(gov, survey, is_denied):
    assert is_denied(lambda: gov["officer"].table("gov_field_surveys").update({
        "status": "verified", "reviewed_by": gov["officer_id"]})
        .eq("id", survey["id"]).execute())


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 7: the survey review policy lets a "
                   "manager update any column (verified_yield, notes, officer_id), not "
                   "only status and reviewer columns")
def test_review_cannot_change_ground_truth(gov, survey, service):
    from postgrest.exceptions import APIError

    try:
        gov["manager"].table("gov_field_surveys").update({
            "status": "verified", "reviewed_by": gov["manager_id"],
            "verified_yield": 99.0}).eq("id", survey["id"]).execute()
    except APIError:
        pass
    row = service.table("gov_field_surveys").select("verified_yield") \
        .eq("id", survey["id"]).execute().data[0]
    assert row["verified_yield"] == 3.1


def test_employee_cannot_delete_survey(gov, survey, is_denied):
    assert is_denied(lambda: gov["officer"].table("gov_field_surveys").delete()
                     .eq("id", survey["id"]).execute())


def test_manager_cannot_grant_super_admin(gov, accounts, is_denied):
    uid, _ = accounts.user("escalate")
    assert is_denied(lambda: gov["manager"].table("gov_profiles").insert({
        "id": uid, "full_name": "x", "tier": "super_admin"}).execute())


# --------------------------------------------------------------- research
@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 3: dataset_versions accepts client "
                   "INSERTs (storage_path included); only ml-service should create rows")
def test_client_cannot_register_dataset(research, is_denied):
    assert is_denied(lambda: research["trainer"].table("dataset_versions").insert({
        "description": "x", "storage_path": "../../etc/passwd",
        "schema_validated": True, "uploaded_by": research["trainer_id"]}).execute())


def test_viewer_cannot_register_dataset(research, is_denied):
    assert is_denied(lambda: research["viewer"].table("dataset_versions").insert({
        "description": "x", "storage_path": "research/x.csv",
        "uploaded_by": research["viewer_id"]}).execute())


def _run(r, who, kind):
    return r[who].table("model_runs").insert({
        "run_kind": kind, "model_type": "RandomForest",
        "dataset_version_id": r["dataset"]["id"], "triggered_by": r[who + "_id"]}).execute()


def test_runner_can_queue_evaluation(research):
    assert _run(research, "runner", "evaluation").data


def test_runner_cannot_queue_training(research, is_denied):
    assert is_denied(lambda: _run(research, "runner", "training"))


def test_viewer_cannot_queue_anything(research, is_denied):
    assert is_denied(lambda: _run(research, "viewer", "evaluation"))


def test_trainer_can_queue_training(research):
    assert _run(research, "trainer", "training").data


def test_researcher_cannot_promote(research, service, is_denied):
    run = service.table("model_runs").insert({
        "run_kind": "training", "model_type": "RandomForest", "job_status": "completed",
        "status": "candidate", "triggered_by": research["trainer_id"],
        "dataset_version_id": research["dataset"]["id"]}).execute().data[0]
    assert is_denied(lambda: research["trainer"].table("model_runs")
                     .update({"status": "production"}).eq("id", run["id"]).execute())
    assert research["lead"].table("model_runs").update({"status": "approved"}) \
        .eq("id", run["id"]).execute().data


def test_researcher_cannot_edit_own_flags(research, is_denied):
    assert is_denied(lambda: research["viewer"].table("research_profiles")
                     .update({"can_train_models": True})
                     .eq("id", research["viewer_id"]).execute())


def test_researcher_cannot_write_logs(research, is_denied, service):
    run = _run(research, "trainer", "training").data[0]
    assert is_denied(lambda: research["trainer"].table("model_run_logs").insert({
        "model_run_id": run["id"], "line": "forged"}).execute())
