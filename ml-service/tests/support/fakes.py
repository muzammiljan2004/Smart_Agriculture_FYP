"""In-memory stand-ins for everything ml-service talks to over the network.

Used by tests/conftest.py and by tests/support/mock_server.py (the mocked
ml-service the load test and Playwright run against). Nothing here opens a
socket: the offline suite must pass on a machine with no network at all.

FakeDB implements the slice of the supabase-py fluent API that app/ uses
(grep `db()` in app/ for the list) over plain dicts. It is deliberately NOT a
Postgres emulator: no RLS, no constraints, no triggers. ml-service runs on the
service_role key, which bypasses RLS anyway, so the API tests exercise the
Python-side checks (current_user_id, owned_farm). Policies and constraints are
tested against a real local stack in tests/db/.
"""
import copy
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

# --------------------------------------------------------------- users
FARMER_A = "00000000-0000-4000-8000-00000000000a"
FARMER_B = "00000000-0000-4000-8000-00000000000b"
GOV_SUPER = "00000000-0000-4000-8000-0000000000g1"
GOV_MANAGER = "00000000-0000-4000-8000-0000000000g2"
GOV_EMPLOYEE = "00000000-0000-4000-8000-0000000000g3"
RES_LEAD = "00000000-0000-4000-8000-0000000000r1"
RES_TRAINER = "00000000-0000-4000-8000-0000000000r2"
RES_READONLY = "00000000-0000-4000-8000-0000000000r3"

TOKENS = {f"token-{u}": u for u in (FARMER_A, FARMER_B, GOV_SUPER, GOV_MANAGER,
                                    GOV_EMPLOYEE, RES_LEAD, RES_TRAINER, RES_READONLY)}
EXPIRED_TOKEN = "token-expired"


def bearer(user_id):
    return {"Authorization": f"Bearer token-{user_id}"}


# --------------------------------------------------------------- query builder
class _Result:
    def __init__(self, data):
        self.data = data
        self.count = len(data) if isinstance(data, list) else None


class _Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.orders = [], []
        self.op, self.payload, self.on_conflict = "select", None, None
        self._limit, self._single, self._negate = None, False, False

    # -- verbs
    def select(self, *_cols, **_kw):
        self.op = "select" if self.op == "select" else self.op
        return self

    def insert(self, payload, **_kw):
        self.op, self.payload = "insert", payload
        return self

    def upsert(self, payload, on_conflict=None, **_kw):
        self.op, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def update(self, payload, **_kw):
        self.op, self.payload = "update", payload
        return self

    def delete(self, **_kw):
        self.op = "delete"
        return self

    # -- filters
    def _add(self, fn):
        neg, self._negate = self._negate, False
        self.filters.append((lambda r: not fn(r)) if neg else fn)
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    def eq(self, c, v):
        return self._add(lambda r: _norm(r.get(c)) == _norm(v))

    def neq(self, c, v):
        return self._add(lambda r: _norm(r.get(c)) != _norm(v))

    def gt(self, c, v):
        return self._add(lambda r: r.get(c) is not None and _norm(r[c]) > _norm(v))

    def gte(self, c, v):
        return self._add(lambda r: r.get(c) is not None and _norm(r[c]) >= _norm(v))

    def lt(self, c, v):
        return self._add(lambda r: r.get(c) is not None and _norm(r[c]) < _norm(v))

    def lte(self, c, v):
        return self._add(lambda r: r.get(c) is not None and _norm(r[c]) <= _norm(v))

    def in_(self, c, vals):
        vals = {_norm(v) for v in vals}
        return self._add(lambda r: _norm(r.get(c)) in vals)

    def is_(self, c, v):
        want_null = str(v).lower() in ("null", "none")
        return self._add(lambda r: (r.get(c) is None) == want_null)

    def match(self, d):
        for k, v in d.items():
            self.eq(k, v)
        return self

    def filter(self, c, op, v):
        return getattr(self, {"eq": "eq", "neq": "neq", "gt": "gt", "gte": "gte",
                              "lt": "lt", "lte": "lte"}[op])(c, v)

    def order(self, c, desc=False, **_kw):
        self.orders.append((c, desc))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def single(self):
        self._single = True
        return self

    maybe_single = single

    # -- execution
    def _match(self, r):
        return all(f(r) for f in self.filters)

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        self.db.calls.append((self.table, self.op))
        if self.op == "insert":
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            out = [self.db._new_row(self.table, i) for i in items]
            rows.extend(out)
            return _Result(copy.deepcopy(out))
        if self.op == "upsert":
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            keys = [k.strip() for k in (self.on_conflict or "id").split(",")]
            out = []
            for i in items:
                hit = next((r for r in rows if all(_norm(r.get(k)) == _norm(i.get(k))
                                                   for k in keys)), None)
                if hit:
                    hit.update(i)
                    out.append(hit)
                else:
                    new = self.db._new_row(self.table, i)
                    rows.append(new)
                    out.append(new)
            return _Result(copy.deepcopy(out))
        hits = [r for r in rows if self._match(r)]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
            return _Result(copy.deepcopy(hits))
        if self.op == "delete":
            self.db.tables[self.table] = [r for r in rows if r not in hits]
            return _Result(copy.deepcopy(hits))
        for c, desc in reversed(self.orders):
            hits.sort(key=lambda r: (r.get(c) is None, _norm(r.get(c))), reverse=desc)
        if self._limit is not None:
            hits = hits[: self._limit]
        hits = copy.deepcopy(hits)
        if self._single:
            return _Result(hits[0] if hits else None)
        return _Result(hits)


def _norm(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    return str(v)


class _Admin:
    def __init__(self, db):
        self.db = db

    def get_user_by_id(self, uid):
        u = self.db.users.get(uid)
        if not u:
            raise LookupError("no such user")
        return SimpleNamespace(user=SimpleNamespace(id=uid, email=u["email"]))

    def create_user(self, attrs):
        uid = str(uuid.uuid4())
        self.db.users[uid] = {"email": attrs["email"]}
        return SimpleNamespace(user=SimpleNamespace(id=uid, email=attrs["email"]))

    def delete_user(self, uid):
        self.db.users.pop(uid, None)


class _Auth:
    def __init__(self, db):
        self.db = db
        self.admin = _Admin(db)

    def get_user(self, token):
        if self.db.auth_down:
            raise ConnectionError("auth service unreachable")
        uid = TOKENS.get(token)
        if not uid:
            raise ValueError("invalid JWT")
        return SimpleNamespace(user=SimpleNamespace(id=uid))


class FakeDB:
    """Callable like app.db.db: `db()` returns the client."""

    def __init__(self):
        self.tables: dict[str, list] = {}
        self.calls: list = []
        self.users = {u: {"email": f"{u[-3:]}@example.invalid"} for u in TOKENS.values()}
        self.auth_down = False
        self.auth = _Auth(self)

    def __call__(self):
        return self

    def table(self, name):
        return _Query(self, name)

    def rows(self, name):
        return self.tables.get(name, [])

    def _new_row(self, table, item):
        row = copy.deepcopy(item)
        row.setdefault("id", str(uuid.uuid4()))
        now = datetime.now(timezone.utc).isoformat()
        row.setdefault("created_at", now)
        if table == "alerts":
            row.setdefault("resolved", False)
            row.setdefault("triggered_at", now)
            row.setdefault("emailed_at", None)
        return row


# --------------------------------------------------------------- seed data
def farm(owner=FARMER_A, crop="wheat", district="Sheikhupura", planted="2025-11-15", **kw):
    row = {
        "id": str(uuid.uuid4()), "owner_id": owner, "farmer_name": "Test Farmer",
        "district": district, "crop_type": crop, "season": "rabi",
        "gps_lat": 31.70, "gps_lng": 73.98, "planting_date": planted,
        "water_source": "canal", "salinity_flag": "none", "last_crop": "rice",
        "area_hectares": 2.0, "harvest_confirmed": False, "actual_harvest_date": None,
        "polygon_geojson": None, "area_ha": None, "boundary_source": None,
    }
    row.update(kw)
    return row


def sat_row(farm_id, d, ndvi=0.72, marker="point", **kw):
    row = {"farm_id": farm_id, "date": d, "ndvi": ndvi,
           "evi": None if ndvi is None else round(ndvi * 0.7, 4),
           "ndwi": 0.22, "savi": None if ndvi is None else round(ndvi * 0.65, 4),
           "nbr": 0.41, "vv": None,
           "vh": None, "cloud_pct": 5.0, "valid_px": 180, "source": "S2",
           "feature_geometry": marker, "valid_pixel_fraction": None,
           "effective_area_ha": None, "px_ndvi_median": None, "px_ndvi_tmean": None,
           "px_outlier_frac": None}
    row.update(kw)
    return row


def season_rows(farm_id, start, n=10, step=12, peak=0.82, marker="point"):
    """A green-up curve: low at sowing, rising to `peak`."""
    d0 = date.fromisoformat(start)
    return [sat_row(farm_id, (d0 + timedelta(days=i * step)).isoformat(),
                    ndvi=round(0.2 + (peak - 0.2) * min(1, i / (n * 0.7)), 4),
                    marker=marker)
            for i in range(n)]


# --------------------------------------------------------------- Earth Engine
class FakeEE:
    """Scenario switch for every Earth Engine entry point the API uses.

    mode: 'clear' | 'cloudy' | 'empty' | 'timeout' | 'auth'
    """

    def __init__(self):
        self.mode = "clear"
        self.calls = 0

    def _raise(self):
        from app.gee import NoImagery

        if self.mode == "timeout":
            raise TimeoutError("no response after 300s wall clock")
        if self.mode == "auth":
            raise PermissionError("Earth Engine: caller does not have permission "
                                  "(project not registered)")
        if self.mode in ("empty", "cloudy"):
            raise NoImagery("no Sentinel-2 or Sentinel-1 observations for this field")

    def field_series(self, lat, lng, area, start, end, radar=True):
        self.calls += 1
        self._raise()
        d0 = date.fromisoformat(str(start)[:10])
        rows = []
        for i in range(12):
            d = (d0 + timedelta(days=10 * i)).isoformat()
            v = round(0.2 + 0.06 * i, 4)
            rows.append({"date": d, "ndvi": v, "evi": v * .7, "ndwi": .2, "savi": v * .65,
                         "nbr": .4, "vv": -11.0, "vh": -17.0, "cloud_pct": 3.0,
                         "valid_px": 150, "sources": ["S2", "S1"]})
        return rows

    def masked_polygon_series(self, geojson, start, end, radar=True):
        rows = self.field_series(None, None, None, start, end)
        meta = {"feature_geometry": "polygon:mask-v1", "masking_version": "mask-v1",
                "valid_pixel_fraction": 0.9, "effective_area_ha": 1.8,
                "edge_fallback": False, "landcover_source": "dynamicworld"}
        for r in rows:
            r.update({k: meta[k] for k in ("feature_geometry", "masking_version",
                                           "valid_pixel_fraction", "effective_area_ha")})
        return rows, meta

    def soil_profile(self, lat, lng):
        self.calls += 1
        self._raise()
        return {"ph": 7.8, "clay_pct": 22.0, "silt_pct": 40.0, "sand_pct": 38.0,
                "texture_class": 9, "texture": "loam", "bulk_dens": 1.45,
                "water_33k": 24.0, "soc_raw": 40}

    def crop_check(self, *a, **k):
        self.calls += 1
        self._raise()
        return {"status": "match", "headline": "The satellite pattern matches wheat.",
                "reasons": [], "notes": [], "observations": 30, "range": None}


# --------------------------------------------------------------- Open-Meteo
class FakeOpenMeteo:
    """Replaces urllib.request.urlopen for Open-Meteo URLs. mode: 'ok' | 'down'."""

    def __init__(self):
        self.mode = "ok"
        self.calls = 0

    def climate(self, lat, lng, years=10):
        self.calls += 1
        if self.mode == "down":
            raise ConnectionError("open-meteo unreachable")
        monthly = {m: {"tmax_c": 20 + m, "tmin_c": 8 + m / 2, "rain_mm": 30.0,
                       "frost_days": 0.0} for m in range(1, 13)}
        return {"tmax_mean_c": 30.0, "tmin_mean_c": 17.0, "tmax_hottest_c": 41.0,
                "tmin_coldest_c": 4.0, "annual_rain_mm": 520.0,
                "frost_days_per_year": 2.0, "years_used": years, "monthly": monthly}

    def forecast(self, lat, lng, days=16, timeout=60):
        self.calls += 1
        if self.mode == "down":
            raise ConnectionError("open-meteo unreachable")
        today = date.today()
        return {
            "time": [(today + timedelta(days=i)).isoformat() for i in range(days)],
            "temperature_2m_max": [28.0] * days, "temperature_2m_min": [12.0] * days,
            "precipitation_sum": [0.0] * days, "wind_gusts_10m_max": [20.0] * days}

    def climate_normals(self, lat, lng, years=10, end_year=None):
        return self.climate(lat, lng, years)


# --------------------------------------------------------------- SMTP
class FakeSMTP:
    """Drop-in for smtplib.SMTP that records messages. mode: 'ok' | 'down'."""

    sent: list = []
    mode = "ok"

    def __init__(self, host, port, timeout=None):
        if FakeSMTP.mode == "down":
            raise OSError("SMTP server unreachable")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


# --------------------------------------------------------------- model bundle
_BUNDLE = None


def small_bundle():
    """A real RandomForest on the committed training CSV, base features only.

    Same schema as the base model.pkl (5 indices + crop one-hot), so build_vector,
    predict and the crop refusal run exactly as in production -- but it needs no
    77 MB gitignored pickle, so the suite runs on a fresh clone and in CI.
    Trained once per process; 25 trees keeps it under a few seconds.
    """
    global _BUNDLE
    if _BUNDLE is not None:
        return _BUNDLE
    import csv
    from collections import Counter
    from pathlib import Path

    import numpy as np
    from sklearn.ensemble import RandomForestRegressor

    from app.crops import CROPS, FEATURE_NAMES, INDEX_FEATURES, one_hot

    path = Path(__file__).resolve().parents[2] / "data" / "training_data_real.csv"
    X, y, crops = [], [], []
    with path.open(encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            if r["crop_type"] not in CROPS or r["season"] in ("2021-22", "2022-23"):
                continue
            try:
                X.append([float(r[k]) for k in INDEX_FEATURES] + one_hot(r["crop_type"]))
                y.append(float(r["actual_yield"]))
                crops.append(r["crop_type"])
            except ValueError:
                continue
    model = RandomForestRegressor(n_estimators=25, random_state=42, n_jobs=1)
    model.fit(np.array(X), np.array(y))
    _BUNDLE = {
        "model": model, "feature_names": list(FEATURE_NAMES),
        "trained_crops": sorted(set(crops)), "crop_rows": dict(Counter(crops)),
        "per_crop_r2": {}, "source": "test:training_data_real.csv",
        "n_rows": len(y), "model_name": "RandomForest-test-bundle", "metrics": None,
    }
    return _BUNDLE
