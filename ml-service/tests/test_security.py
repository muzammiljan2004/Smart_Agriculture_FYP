"""Injection strings through every API input, and a secrets scan.

The secrets scan reports FILE:LINE and the pattern name only. It never prints
the matched value, so a failing run does not leak the secret into CI logs.
"""
import base64
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.support.fakes import FARMER_A, RES_TRAINER, bearer

ROOT = Path(__file__).resolve().parents[2]

PAYLOADS = [
    "'; DROP TABLE farms; --",
    "\" OR \"1\"=\"1",
    "1; select pg_sleep(5)",
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "{{7*7}}${7*7}",
    "../../../../etc/passwd",
    "\u0000null\u0000byte",
    "Robert'); DELETE FROM predictions;--",
]


@pytest.mark.parametrize("p", PAYLOADS)
def test_injection_in_path_params_is_plain_404(client, p):
    from urllib.parse import quote

    r = client.get(f"/farms/{quote(p, safe='')}/predict", headers=bearer(FARMER_A))
    assert r.status_code in (404, 422), r.status_code
    assert "Traceback" not in r.text


@pytest.mark.parametrize("p", PAYLOADS)
def test_injection_in_crop_type_is_refused_as_data(client, p):
    r = client.post("/predict", json={"ndvi": .5, "evi": .3, "ndwi": .1, "savi": .3,
                                      "nbr": .2, "crop_type": p}, headers=bearer(FARMER_A))
    assert r.status_code in (400, 422)
    assert r.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("p", PAYLOADS)
def test_injection_in_farm_text_fields_reaches_pdf_as_text(client, seed_farm, p):
    f = seed_farm(farmer_name=p[:60], district="Okara")
    r = client.get(f"/farms/{f['id']}/report", headers=bearer(FARMER_A))
    assert r.status_code == 200 and r.content[:5] == b"%PDF-"


@pytest.mark.parametrize("p", PAYLOADS)
def test_injection_in_dataset_description_is_stored_verbatim(client, fake_db, p,
                                                             monkeypatch, tmp_path):
    from app import research

    monkeypatch.setattr(research, "DATA_DIR", tmp_path)
    fake_db.tables["research_profiles"] = [{"id": RES_TRAINER, "tier": "researcher",
                                            "can_run_models": True,
                                            "can_train_models": True, "status": "active"}]
    csv = ("date,ndvi,evi,ndwi,savi,nbr,actual_yield\n"
           "2021-03-01,0.6,0.4,0.1,0.4,0.3,3.1\n").encode()
    r = client.post("/research/datasets", headers=bearer(RES_TRAINER),
                    files={"file": ("a.csv", csv, "text/csv")},
                    data={"description": p})
    if p.strip("\u0000").strip():
        assert r.status_code == 200, r.text
        # Stored as data; escaping on display is React's job (no dangerouslySetInnerHTML).
        assert fake_db.rows("dataset_versions")[0]["description"] == p.strip()
    else:
        assert r.status_code == 422


def test_no_sql_is_built_by_string_formatting():
    """All DB access goes through PostgREST builders, which parameterise."""
    hits = []
    for f in (ROOT / "ml-service/app").glob("*.py"):
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"""(execute|rpc|sql)\(\s*f["']""", line) or \
               re.search(r"""f["'][^"']*\b(select|insert|update|delete)\b[^"']*\bfrom\b""",
                         line, re.I):
                hits.append(f"{f.name}:{i}")
    assert hits == [], hits


# icons.jsx injects SVG path strings that are compile-time constants in the
# same file; nothing from the database, URL or a user reaches them.
RAW_HTML_ALLOWED = {"icons.jsx"}


def test_frontend_never_injects_raw_html():
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "frontend/src").rglob("*.jsx")
            if "dangerouslySetInnerHTML" in p.read_text(encoding="utf-8")
            and p.name not in RAW_HTML_ALLOWED]
    assert hits == [], hits
    icons = (ROOT / "frontend/src/gov/lib/icons.jsx").read_text(encoding="utf-8")
    assert "__html: d }" in icons and "props" not in icons.split("__html")[1][:20]


# --------------------------------------------------------------- secrets
PATTERNS = {
    "private key block": re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"),
    "google service account": re.compile(r'"type":\s*"service_account"'),
    "supabase secret key": re.compile(r"\bsb_secret_[A-Za-z0-9_-]{20,}"),
    "service role env assignment": re.compile(
        r"SUPABASE_SERVICE_ROLE_KEY\s*=\s*['\"]?eyJ[A-Za-z0-9_-]{10,}"),
    "gmail app password assignment": re.compile(
        r"GMAIL_APP_PASSWORD\s*=\s*['\"]?[a-z]{4}\s?[a-z]{4}\s?[a-z]{4}\s?[a-z]{4}\b"),
}
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.(eyJ[A-Za-z0-9_-]{8,})\.[A-Za-z0-9_-]{8,}")


def _jwt_role(payload_b64):
    try:
        pad = "=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64 + pad)).get("role")
    except Exception:  # noqa: BLE001
        return None


def scan(paths):
    """[(file:line, pattern name)] -- never the value."""
    out = []
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for name, rx in PATTERNS.items():
                m = rx.search(line)
                # Placeholders like xxxxxxxxxxxxxxxx (fewer than 4 distinct
                # characters after the '=') are examples, not secrets.
                if m and len(set(line.split("=", 1)[-1].strip(" '\"").replace(" ", ""))) >= 4:
                    out.append((f"{p}:{i}", name))
            for m in JWT.finditer(line):
                if _jwt_role(m.group(1)) == "service_role":
                    out.append((f"{p}:{i}", "service_role JWT"))
    return out


def _tracked_files():
    try:
        names = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                               text=True, check=True).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git not available")
    skip = (".png", ".jpg", ".pdf", ".xlsx", ".pkl", ".pptx", ".jpeg")
    return [ROOT / n for n in names if not n.lower().endswith(skip)]


def test_scanner_detects_a_planted_service_role_jwt(tmp_path):
    body = base64.urlsafe_b64encode(json.dumps({"role": "service_role"}).encode()) \
        .decode().rstrip("=")
    f = tmp_path / "leak.js"
    f.write_text(f'const k = "eyJhbGciOiJIUzI1NiJ9.{body}.c2lnbmF0dXJlc2ln"\n')
    assert scan([f]) == [(f"{f}:1", "service_role JWT")]


def test_no_secrets_in_git_tracked_files():
    found = scan(_tracked_files())
    assert found == [], "secret patterns at (value not shown): " + \
        ", ".join(f"{loc} [{name}]" for loc, name in found)


def test_no_service_role_key_in_frontend_source():
    found = scan(list((ROOT / "frontend/src").rglob("*.js*")))
    assert found == [], found
    for p in (ROOT / "frontend/src").rglob("*.js*"):
        assert "SERVICE_ROLE" not in p.read_text(encoding="utf-8"), p


def test_no_service_role_key_in_built_bundle():
    dist = ROOT / "frontend/dist"
    if not dist.exists():
        pytest.skip("frontend/dist not built; run npm run build first")
    found = scan(list(dist.rglob("*.js")) + list(dist.rglob("*.html")))
    assert found == [], found
