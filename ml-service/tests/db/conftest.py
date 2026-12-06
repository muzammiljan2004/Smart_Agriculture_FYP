"""Database / RLS fixtures. LOCAL SUPABASE OR A DEDICATED BRANCH ONLY.

Needs:
  TEST_SUPABASE_URL           e.g. http://127.0.0.1:54321 (supabase start)
  TEST_SUPABASE_ANON_KEY
  TEST_SUPABASE_SERVICE_KEY
  TEST_DATABASE_URL           optional, for SQL-level checks (pg_class, casts),
                              e.g. postgresql://postgres:postgres@127.0.0.1:54322/postgres

Without the first three every test here SKIPS with a message. It never falls
back to SUPABASE_URL / the live project: the guard below refuses to run if the
test URL is the live project's URL, even when someone sets it by mistake.
"""
import os
import uuid
from pathlib import Path

import pytest

LIVE_REF = "gvqqqaodupcwnbayuiau"      # the production project; never a test target
REQUIRED = ("TEST_SUPABASE_URL", "TEST_SUPABASE_ANON_KEY", "TEST_SUPABASE_SERVICE_KEY")


def _live_url():
    env = Path(__file__).resolve().parents[2] / ".env"
    if not env.exists():
        return None
    for line in env.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("SUPABASE_URL="):
            return line.split("=", 1)[1].strip().strip("'\"").rstrip("/")
    return None


@pytest.fixture(scope="session")
def test_env():
    missing = [k for k in REQUIRED if not os.environ.get(k)]
    if missing:
        pytest.skip("db tests need a local Supabase (supabase start) or a dedicated "
                    f"branch; set {', '.join(missing)}. Not falling back to the live project.")
    url = os.environ["TEST_SUPABASE_URL"].rstrip("/")
    live = _live_url()
    if LIVE_REF in url or (live and url == live):
        pytest.exit("TEST_SUPABASE_URL points at the LIVE project. Refusing to run.",
                    returncode=3)
    return {"url": url, "anon": os.environ["TEST_SUPABASE_ANON_KEY"],
            "service": os.environ["TEST_SUPABASE_SERVICE_KEY"]}


@pytest.fixture(scope="session")
def service(test_env):
    from supabase import create_client

    return create_client(test_env["url"], test_env["service"])


@pytest.fixture(scope="session")
def sql():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SQL-level check needs TEST_DATABASE_URL (local: "
                    "postgresql://postgres:postgres@127.0.0.1:54322/postgres)")
    if LIVE_REF in dsn:
        pytest.exit("TEST_DATABASE_URL points at the LIVE project. Refusing.", returncode=3)
    psycopg = pytest.importorskip("psycopg")
    conn = psycopg.connect(dsn, autocommit=True)
    yield conn
    conn.close()


class Accounts:
    """Creates throwaway auth users and signed-in clients; deletes them after."""

    def __init__(self, env, service):
        self.env, self.service, self.ids = env, service, []

    def user(self, label="u"):
        from supabase import create_client

        email = f"test-{label}-{uuid.uuid4().hex[:8]}@example.invalid"
        pw = "Test-" + uuid.uuid4().hex
        uid = self.service.auth.admin.create_user(
            {"email": email, "password": pw, "email_confirm": True}).user.id
        self.ids.append(uid)
        c = create_client(self.env["url"], self.env["anon"])
        c.auth.sign_in_with_password({"email": email, "password": pw})
        return uid, c

    def anon(self):
        from supabase import create_client

        return create_client(self.env["url"], self.env["anon"])

    def cleanup(self):
        for uid in self.ids:
            try:
                self.service.auth.admin.delete_user(uid)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture
def accounts(test_env, service):
    a = Accounts(test_env, service)
    yield a
    a.cleanup()


def denied(fn):
    """True when PostgREST refused the call or it touched no rows."""
    from postgrest.exceptions import APIError

    try:
        res = fn()
    except APIError:
        return True
    return not res.data


@pytest.fixture
def is_denied():
    return denied


def farm_payload(owner_id=None, **kw):
    row = {"farmer_name": "RLS Test", "gps_lat": 31.70, "gps_lng": 73.98,
           "district": "Sheikhupura", "crop_type": "wheat", "season": "rabi"}
    if owner_id:
        row["owner_id"] = owner_id
    row.update(kw)
    return row


@pytest.fixture
def farm_row():
    return farm_payload
