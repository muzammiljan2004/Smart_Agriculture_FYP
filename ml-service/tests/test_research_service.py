"""Researcher-portal service: upload validation, permissions, run start,
dataset paths and model types. Offline (FakeDB, no threads actually started)."""
import pytest

from app import research
from tests.support.fakes import RES_LEAD, RES_READONLY, RES_TRAINER, bearer

GOOD = ("date,district,crop_type,ndvi,evi,ndwi,savi,nbr,actual_yield\n"
        "2021-03-01,Okara,wheat,0.61,0.40,0.12,0.41,0.30,3.1\n"
        "2022-03-01,Okara,wheat,0.58,0.38,0.10,0.39,0.28,2.9\n")


@pytest.fixture
def profiles(fake_db):
    fake_db.tables["research_profiles"] = [
        {"id": RES_LEAD, "tier": "research_lead", "can_run_models": True,
         "can_train_models": True, "status": "active"},
        {"id": RES_TRAINER, "tier": "researcher", "can_run_models": True,
         "can_train_models": True, "status": "active"},
        {"id": RES_READONLY, "tier": "researcher", "can_run_models": False,
         "can_train_models": False, "status": "active"},
    ]
    return fake_db


@pytest.fixture
def no_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(research, "DATA_DIR", tmp_path)
    return tmp_path


def _upload(client, who, content, name="d.csv", description="test snapshot"):
    return client.post("/research/datasets", headers=bearer(who),
                       files={"file": (name, content, "text/csv")},
                       data={"description": description})


# --------------------------------------------------------------- upload
def test_valid_upload_registers_dataset(client, profiles, no_disk):
    r = _upload(client, RES_TRAINER, GOOD.encode())
    assert r.status_code == 200, r.text
    assert r.json()["record_count"] == 2
    row = profiles.rows("dataset_versions")[0]
    assert row["schema_validated"] is True and row["storage_path"].startswith("research/")
    assert len(list(no_disk.iterdir())) == 1


@pytest.mark.parametrize("content,word", [
    (b"", "empty"),
    (b"name,age\nali,30\n", "column"),
    (b"\xff\xfe\x00\x00binary\x00junk", "UTF-8"),
    (b"date,ndvi,evi,ndwi,savi,nbr,actual_yield\n", "row"),
    (b"%PDF-1.4 not a csv", "column"),
])
def test_bad_upload_is_rejected_with_reason_and_nothing_saved(client, profiles, no_disk,
                                                              content, word):
    r = _upload(client, RES_TRAINER, content)
    assert r.status_code == 422, r.text
    assert word.lower() in r.json()["detail"].lower()
    assert profiles.rows("dataset_versions") == [] and list(no_disk.iterdir()) == []


def test_huge_upload_is_413_and_nothing_saved(client, profiles, no_disk):
    r = _upload(client, RES_TRAINER, GOOD.encode() + b"9" * (33 * 1024 * 1024))
    assert r.status_code == 413
    assert list(no_disk.iterdir()) == []


def test_upload_needs_can_train(client, profiles, no_disk):
    r = _upload(client, RES_READONLY, GOOD.encode())
    assert r.status_code == 403 and "can_train_models" in r.json()["detail"]


def test_upload_by_non_researcher_is_403(client, profiles, no_disk):
    from tests.support.fakes import FARMER_A

    assert _upload(client, FARMER_A, GOOD.encode()).status_code == 403


def test_upload_filename_cannot_escape_data_dir(client, profiles, no_disk):
    r = _upload(client, RES_TRAINER, GOOD.encode(), name="../../evil.csv")
    assert r.status_code == 200
    files = list(no_disk.iterdir())
    assert len(files) == 1 and files[0].parent == no_disk and ".." not in files[0].name


# --------------------------------------------------------------- dataset paths
def _ds(fake_db, path, validated=True):
    fake_db.tables["dataset_versions"] = [{"id": "ds-1", "storage_path": path,
                                           "schema_validated": validated}]
    return {"id": "run-1", "run_kind": "evaluation", "dataset_version_id": "ds-1",
            "models_selected": ["v-1"], "model_type": "RandomForest"}


def _error(run):
    try:
        research._run_evaluation(run)
    except research.DatasetInvalid as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"
    return None


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 3: evaluation resolves storage_path "
                   "without confining it to DATA_DIR, so ../ paths are followed and the "
                   "error reveals whether a file outside it exists")
@pytest.mark.parametrize("outside", ["../app/main.py", "../../README.md"])
def test_relative_escape_path_is_rejected(fake_db, outside):
    exists = _error(_ds(fake_db, outside))
    missing = _error(_ds(fake_db, "../app/does_not_exist.py"))
    assert exists == missing and "missing from disk" not in (exists or "")


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 3: an absolute storage_path is used "
                   "as-is by evaluation")
def test_absolute_path_is_rejected(fake_db):
    msg = _error(_ds(fake_db, __file__))
    assert msg and "outside" in msg.lower()


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 3: _run_evaluation never checks "
                   "schema_validated (training does)")
def test_unvalidated_dataset_cannot_be_evaluated(fake_db):
    msg = _error(_ds(fake_db, "training_data_real.csv", validated=False))
    assert msg and "schema validation" in msg


def test_unvalidated_dataset_cannot_be_trained(fake_db):
    _ds(fake_db, "training_data_real.csv", validated=False)
    with pytest.raises(research.DatasetInvalid, match="schema validation"):
        research._run_training({"id": "run-2", "run_kind": "training",
                                "model_type": "RandomForest",
                                "dataset_version_id": "ds-1"})


# --------------------------------------------------------------- model types
@pytest.mark.parametrize("mt", ["CNN", "SVM", "", "randomforest"])
def test_unsupported_model_type_message(fake_db, mt):
    with pytest.raises(research.DatasetInvalid) as e:
        research._run_training({"id": "r", "run_kind": "training", "model_type": mt,
                                "dataset_version_id": "ds"})
    msg = str(e.value)
    assert "cannot be trained here" in msg and "RandomForest" in msg and "XGBoost" in msg


def test_trainable_types():
    assert research.TRAINABLE == {"RandomForest", "XGBoost", "LSTM"}


# --------------------------------------------------------------- start
@pytest.fixture
def queued(profiles, monkeypatch):
    profiles.tables["model_runs"] = [{"id": "run-9", "triggered_by": RES_TRAINER,
                                      "job_status": "queued", "run_kind": "training"}]
    started = []
    monkeypatch.setattr(research, "start", lambda rid: started.append(rid))
    return started


def test_start_by_owner(client, queued):
    r = client.post("/research/runs/run-9/start", headers=bearer(RES_TRAINER))
    assert r.status_code == 200 and r.json()["started"] is True and queued == ["run-9"]


def test_start_by_other_researcher_is_403(client, queued, profiles):
    profiles.tables["research_profiles"].append(
        {"id": "00000000-0000-4000-8000-0000000000r4", "tier": "researcher",
         "can_run_models": True, "can_train_models": True, "status": "active"})
    from tests.support import fakes
    fakes.TOKENS["token-r4"] = "00000000-0000-4000-8000-0000000000r4"
    try:
        r = client.post("/research/runs/run-9/start",
                        headers={"Authorization": "Bearer token-r4"})
        assert r.status_code == 403 and queued == []
    finally:
        fakes.TOKENS.pop("token-r4")


def test_start_by_lead_is_allowed(client, queued):
    assert client.post("/research/runs/run-9/start",
                       headers=bearer(RES_LEAD)).status_code == 200


def test_start_unknown_run_is_404(client, queued):
    assert client.post("/research/runs/nope/start",
                       headers=bearer(RES_TRAINER)).status_code == 404


def test_start_finished_run_is_idempotent(client, queued, profiles):
    profiles.tables["model_runs"][0]["job_status"] = "completed"
    r = client.post("/research/runs/run-9/start", headers=bearer(RES_TRAINER))
    assert r.json()["started"] is False and queued == []


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 12: /start checks job_status then "
                   "hands off to a thread; nothing flips the row atomically, so two quick "
                   "requests both pass the 'queued' check and start the job twice")
def test_double_start_runs_once(client, queued):
    for _ in range(2):
        client.post("/research/runs/run-9/start", headers=bearer(RES_TRAINER))
    assert queued == ["run-9"]


def test_execute_skips_non_queued_rows(fake_db, monkeypatch):
    fake_db.tables["model_runs"] = [{"id": "r", "job_status": "running",
                                     "run_kind": "training", "model_type": "RandomForest"}]
    called = []
    monkeypatch.setattr(research, "_run_training", lambda run: called.append(run) or {})
    research._execute("r")
    assert called == []
