"""Window features from Landsat (and Landsat + Sentinel-2) per-date observations.

Pure Python, no Earth Engine, no database. That is the point of the module:
scripts.train_landsat calls window_features() on DISTRICT observations and
app.main calls the SAME function on a FARM's stored observations, so the two
cannot produce different columns or compute a column differently. The parity
test in tests/test_landsat.py holds them to it.

Every name is prefixed so it can never collide with the production schema:
  ls_   Landsat only
  s2_   Sentinel-2 per-date coverage (the composite features keep their names)
  cmb_  the merged two-sensor NDVI series

MISSING IS EXPLICIT. A window with no usable Landsat observation yields None
for every ls_ value and ls_n_obs = 0 -- never a zero standing in for "no
data". The trainer replaces None with TRAINING-split medians and stores them in
the bundle; inference uses the stored medians, and the count columns tell the
forest when that happened.
"""
from __future__ import annotations

from datetime import date

# Blocks, kept separate so the trainer can ablate each one.
REFLECTANCE = ["ls_ndvi_mean", "ls_ndvi_max", "ls_ndwi_mean", "ls_ndmi_mean",
               "ls_evi_mean", "ls_n_obs"]
THERMAL = ["ls_lst_mean", "ls_lst_max", "ls_lst_anom"]
COMBINED = ["s2_n_obs", "cmb_n_obs", "cmb_ndvi_mean", "cmb_ndvi_max",
            "cmb_ls_frac", "cmb_max_gap_days"]
ALL = REFLECTANCE + THERMAL + COMBINED

# Counts are never missing -- zero IS the observation. Everything else may be.
COUNTS = {"ls_n_obs", "s2_n_obs", "cmb_n_obs", "cmb_max_gap_days"}
NULLABLE = [n for n in ALL if n not in COUNTS]

# A Landsat date within this many days of a Sentinel-2 date is the same
# observation of the canopy, not a new one. Sentinel-2 wins those, because it
# is the sensor the production model was trained on; Landsat only fills gaps.
SAME_OBS_DAYS = 2


def _d(v) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def usable(rows, start, end, sown=None, min_px=0):
    """Rows inside [start, end], on/after `sown`, with an NDVI and enough pixels.

    `sown` is the farm's planting date; observations before it describe the
    land BEFORE this crop, the exact case /predict refuses for Sentinel-2.
    Training has no sowing date (district rows), so it passes None and is
    bounded by the window alone -- the same rule the S2 training data follows.
    """
    s, e = _d(start), _d(end)
    sw = _d(sown) if sown else None
    out = []
    for r in rows:
        d = _d(r["date"])
        if d < s or d > e or (sw and d < sw):
            continue
        if r.get("ndvi") is None:
            continue
        if min_px and int(r.get("valid_px") or 0) < min_px:
            continue
        out.append(r)
    return sorted(out, key=lambda r: _d(r["date"]))


def merge_ndvi(s2_rows, ls_rows, same_obs_days=SAME_OBS_DAYS):
    """[{date, ndvi, source}] -- Sentinel-2's series, gap-filled from Landsat.

    `source` is "S2" or "LS" per point: the flag that says which sensor a value
    came from, so the series can be charted honestly and cmb_ls_frac can say
    how much of it is borrowed.

    No cross-sensor NDVI adjustment is applied. OLI and MSI differ by a few
    hundredths of NDVI over vegetation (HLS publishes bandpass coefficients);
    at district means that is below the season-to-season spread. Recorded here
    rather than silently assumed away.
    """
    s2 = [(_d(r["date"]), float(r["ndvi"])) for r in s2_rows if r.get("ndvi") is not None]
    out = [{"date": d.isoformat(), "ndvi": v, "source": "S2"} for d, v in s2]
    s2_days = [d for d, _ in s2]
    for r in ls_rows:
        if r.get("ndvi") is None:
            continue
        d = _d(r["date"])
        if any(abs((d - x).days) <= same_obs_days for x in s2_days):
            continue
        out.append({"date": d.isoformat(), "ndvi": float(r["ndvi"]), "source": "LS"})
    return sorted(out, key=lambda p: p["date"])


def _mean(xs):
    xs = [float(x) for x in xs if x is not None]
    return round(sum(xs) / len(xs), 4) if xs else None


def _max(xs):
    xs = [float(x) for x in xs if x is not None]
    return round(max(xs), 4) if xs else None


def window_features(ls_rows, s2_rows, start, end, sown=None, ls_min_px=0, s2_min_px=0):
    """Every ALL column except ls_lst_anom (which needs a trained baseline).

    `ls_rows` need date, ndvi, ndwi, ndmi, evi, lst_c, valid_px; `s2_rows` need
    date, ndvi, valid_px. Both are filtered here, so callers pass raw rows.
    """
    ls = usable(ls_rows, start, end, sown, ls_min_px)
    s2 = usable(s2_rows, start, end, sown, s2_min_px)
    merged = merge_ndvi(s2, ls)

    days = [_d(start)] + [_d(p["date"]) for p in merged] + [_d(end)]
    gap = max((b - a).days for a, b in zip(days, days[1:]))

    return {
        "ls_ndvi_mean": _mean(r["ndvi"] for r in ls),
        "ls_ndvi_max": _max(r["ndvi"] for r in ls),
        "ls_ndwi_mean": _mean(r.get("ndwi") for r in ls),
        "ls_ndmi_mean": _mean(r.get("ndmi") for r in ls),
        "ls_evi_mean": _mean(r.get("evi") for r in ls),
        "ls_n_obs": len(ls),
        "ls_lst_mean": _mean(r.get("lst_c") for r in ls),
        "ls_lst_max": _max(r.get("lst_c") for r in ls),
        "s2_n_obs": len(s2),
        "cmb_n_obs": len(merged),
        "cmb_ndvi_mean": _mean(p["ndvi"] for p in merged),
        "cmb_ndvi_max": _max(p["ndvi"] for p in merged),
        "cmb_ls_frac": (round(sum(p["source"] == "LS" for p in merged) / len(merged), 4)
                        if merged else None),
        "cmb_max_gap_days": gap,
    }


# ------------------------------------------------------------ LST anomaly

def lst_baseline(rows):
    """{"by_dc": {"district|crop": mean}, "by_crop": {crop: mean}}.

    `rows` is (district, crop, ls_lst_mean) for TRAINING rows only. The
    caller is responsible for that, exactly as train_real.baselines() is for
    the yield norm: a baseline that includes the held-out season normalises
    each held-out row partly by itself.
    """
    dc, crop = {}, {}
    for d, c, v in rows:
        if v is None:
            continue
        dc.setdefault(f"{d}|{c}", []).append(float(v))
        crop.setdefault(c, []).append(float(v))
    avg = lambda xs: round(sum(xs) / len(xs), 4)     # noqa: E731
    return {"by_dc": {k: avg(v) for k, v in dc.items()},
            "by_crop": {k: avg(v) for k, v in crop.items()}}


def lst_anomaly(lst_mean, district, crop, baseline):
    """Degrees C above (+) or below (-) this district-crop's training mean.

    Falls back to the crop-wide mean for a district never seen with this crop,
    and to None when there is no LST or no baseline at all.
    """
    if lst_mean is None or not baseline:
        return None
    ref = baseline["by_dc"].get(f"{district}|{crop}", baseline["by_crop"].get(crop))
    return None if ref is None else round(float(lst_mean) - ref, 4)


def with_anomaly(feats, district, crop, baseline):
    """feats + ls_lst_anom. Returns a new dict whose keys are exactly ALL."""
    out = dict(feats)
    out["ls_lst_anom"] = lst_anomaly(feats.get("ls_lst_mean"), district, crop, baseline)
    return {k: out[k] for k in ALL}
