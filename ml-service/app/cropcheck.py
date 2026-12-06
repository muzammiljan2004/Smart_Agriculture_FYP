"""Does this field look like the crop the farmer declared? Is it cropland at all?

    python -m app.cropcheck                       # offline self-check
    python -m app.cropcheck 31.70 73.98 rice      # live, needs GEE auth

The yield model trusts the crop label: it reads the crop one-hot far more
strongly than the indices, so a rice field registered as wheat, or a sports
ground registered as anything, comes back near that crop's mean. This module
checks the label against the field's own year of imagery, and only WARNS --
it never blocks a prediction, because a rule-based check is wrong sometimes
and the farmer knows their field.

TWO QUESTIONS, in this order:

  1. Cropland?  An annual crop field in Punjab goes from bare to full canopy
     and back at least once a year. A surface that never swings is not a field
     crop: flat and low is bare, built-up or artificial turf; flat and high is
     grass, trees or an orchard. Dynamic World's land-cover label adds the
     built / trees / water cases a short NDVI series can miss.

  2. Declared crop?  Every crop has a window when its canopy should be full,
     taken from its sowing date and duration in crops.csv. A field that is
     not green in that window is not growing that crop (or was sown far from
     the date entered). The other crops whose windows WERE green are named,
     and a radar flood signature in June-August singles out rice.

NO TRAINED CLASSIFIER, deliberately: there are no field-level crop labels in
this project to train or validate one on. Every threshold is below, with the
measurement behind it.
"""
from datetime import date, timedelta

from app.crops import ALL_CROPS, DEFAULT_SOWING, DURATION_DAYS, SOW_WINDOW

# Full canopy. Real fields in this project peak at 0.85-0.95 (app.field), and
# the district-scale floor is 0.22, so 0.5 is a canopy that has clearly closed
# without asking a thin bajra crop to look like irrigated wheat.
GREEN_NDVI = 0.5
# Something is growing but the canopy never closed: a poor crop, a late one,
# or a different crop -- reported as "weak", not as a mismatch.
WEAK_NDVI = 0.35

# Canopy is full between these fractions of the crop's duration: wheat sown
# 15 Nov peaks mid-Jan to early Mar, rice transplanted 25 Jun mid-Aug to late
# Sep, matching the heading/grain-fill stages in crop_stages.csv.
PEAK_FRAC = (0.4, 0.75)
MIN_OBS_WINDOW = 2

# Cropland test over 12 months. Annual amplitude is p90 - p10, not max - min,
# so one cloud-shadowed scene cannot manufacture a crop cycle.
MIN_OBS_YEAR = 12
CYCLE_AMPLITUDE = 0.25
PERMANENT_GREEN = 0.4        # p90 above this with no cycle = grass/trees/orchard

# Dynamic World classes that are not a field whatever the NDVI says.
NOT_FIELD = ("built", "trees", "water", "shrub_and_scrub")
MIN_CROPS_FRACTION = 0.25

# Paddy transplanting floods the field and radar goes dark. Same VV threshold
# as the v3 rice mask (scripts/pilot_crop_masks.py), which matched PBS rice
# area at r 0.67-0.88. Evidence FOR rice only, never against another crop:
# a heavy irrigation can darken VV for a pass too.
FLOOD_VV_DB = -14.5
FLOOD_MONTHS = ((6, 1), (8, 15))

# Sowing dates further than this outside the crop's sowing window are treated
# as a typing slip: the check falls back to the conventional calendar.
SOW_SLACK_DAYS = 30


def _d(s):
    return s if isinstance(s, date) else date.fromisoformat(str(s)[:10])


def peak_window(crop, sown):
    dur = DURATION_DAYS[crop]
    return (sown + timedelta(days=round(dur * PEAK_FRAC[0])),
            sown + timedelta(days=round(dur * PEAK_FRAC[1])))


def latest_sowing(crop, ref):
    """Conventional sowing date of the most recent cycle whose peak has begun."""
    m, d = DEFAULT_SOWING[crop]
    for y in (ref.year, ref.year - 1, ref.year - 2):
        s = date(y, m, d)
        if peak_window(crop, s)[0] <= ref:
            return s
    return date(ref.year - 2, m, d)


def sowing_plausible(crop, sown):
    (sm, sd), (em, ed) = SOW_WINDOW[crop]
    slack = timedelta(days=SOW_SLACK_DAYS)
    for y in (sown.year - 1, sown.year, sown.year + 1):
        a = date(y, sm, sd)
        b = date(y + (1 if (em, ed) < (sm, sd) else 0), em, ed)
        if a - slack <= sown <= b + slack:
            return True
    return False


def declared_cycle(crop, sown, today):
    """(sowing date the check uses, whether the farmer's date was used)."""
    if sown and sowing_plausible(crop, sown) and sown <= today:
        return sown, True
    return latest_sowing(crop, today), False


def fetch_range(crop, sown, today):
    """12 months ending just after the declared crop's peak, capped at today."""
    s, _ = declared_cycle(crop, sown, today)
    end = min(today, peak_window(crop, s)[1] + timedelta(days=30))
    return end - timedelta(days=365), end


def _pct(vals, q):
    v = sorted(vals)
    return v[min(len(v) - 1, int(q * len(v)))]


def _months(dates):
    """['2026-01', '2026-02'] -> 'Jan-Feb 2026'; scattered months listed."""
    if not dates:
        return ""
    ms = sorted({d.strftime("%Y-%m") for d in dates})
    first, last = date.fromisoformat(ms[0] + "-01"), date.fromisoformat(ms[-1] + "-01")
    if first == last:
        return first.strftime("%b %Y")
    if first.year == last.year:
        return f"{first:%b}-{last:%b %Y}"
    return f"{first:%b %Y}-{last:%b %Y}"


def flood(s1):
    """Date of the darkest June-August radar pass if it reads as standing water."""
    passes = [(_d(r["date"]), r["vv"]) for r in s1 if r.get("vv") is not None
              and FLOOD_MONTHS[0] <= (_d(r["date"]).month, _d(r["date"]).day) <= FLOOD_MONTHS[1]]
    if not passes:
        return None
    on, vv = min(passes, key=lambda p: p[1])
    return {"date": on.isoformat(), "vv_db": vv} if vv < FLOOD_VV_DB else False


def cover_check(ndvi, cover):
    """None if this looks like cropland, else {kind, reasons}."""
    reasons, kind = [], None
    vals = [v for _, v in ndvi]
    if len(vals) >= MIN_OBS_YEAR:
        hi, lo = _pct(vals, 0.9), _pct(vals, 0.1)
        if hi - lo < CYCLE_AMPLITUDE:
            kind = "permanent_green" if hi >= PERMANENT_GREEN else "not_vegetated"
            reasons.append(
                f"Greenness stayed between {lo:.2f} and {hi:.2f} NDVI all year "
                f"({len(vals)} clear images) -- a crop field goes from bare soil "
                f"to a full canopy (0.6-0.9) and back at least once a year.")
    if cover:
        top = max(cover, key=cover.get)
        if cover.get("crops", 0) < MIN_CROPS_FRACTION and top in NOT_FIELD:
            kind = kind or "not_cropland"
            reasons.append(f"Dynamic World land cover marks {cover[top]:.0%} of "
                           f"this area as {top.replace('_', ' ')}, and only "
                           f"{cover.get('crops', 0):.0%} as crops.")
    if not kind:
        return None
    return {"kind": kind, "reasons": reasons}


COVER_HEADLINE = {
    "not_vegetated": "This doesn't look like a crop field: no crop has grown here "
                     "in the past year. It reads as bare ground, a built-up area or "
                     "an artificial surface such as turf.",
    "permanent_green": "This doesn't look like a crop field: it stays green all year "
                       "without the sow-grow-harvest cycle of a field crop. It reads "
                       "as grass, trees or an orchard.",
    "not_cropland": "This location doesn't look like cropland.",
}


def check(s2, s1, cover, crop, sown, today):
    """The verdict. Pure: every input is already fetched, so it is testable offline.

    s2: [{date, ndvi}], s1: [{date, vv}], cover: {dw class: fraction} or None.
    """
    ndvi = sorted((_d(r["date"]), r["ndvi"]) for r in s2 if r.get("ndvi") is not None)
    s, used_farmer_date = declared_cycle(crop, sown, today)
    w0, w1 = peak_window(crop, s)
    fl = flood(s1)
    out = {
        "crop": crop,
        "observations": len(ndvi),
        "range": [ndvi[0][0].isoformat(), ndvi[-1][0].isoformat()] if ndvi else None,
        "green_months": _months([d for d, v in ndvi if v >= GREEN_NDVI]),
        "flooded": fl,
        "land_cover": cover,
        "expected_peak": [w0.isoformat(), w1.isoformat()],
        "sowing_used": s.isoformat(),
        "notes": [],
    }
    if sown and not used_farmer_date:
        out["notes"].append(
            f"The sowing date entered ({sown.isoformat()}) is outside the {crop} "
            f"sowing season, so the conventional {crop} calendar was used instead.")

    bad = cover_check(ndvi, cover)
    if bad:
        return {**out, "status": "not_cropland", "cover": bad["kind"],
                "headline": COVER_HEADLINE[bad["kind"]], "reasons": bad["reasons"]}

    seen = [v for d, v in ndvi if w0 <= d <= min(w1, today)]
    peak = max(seen) if seen else None
    out["peak_ndvi"] = peak
    window = f"{w0:%d %b} - {w1:%d %b %Y}"

    if peak is not None and peak >= GREEN_NDVI:
        reasons = [f"Full canopy (NDVI {peak:.2f}) during {window}, when {crop} "
                   f"should be at its greenest."]
        if crop == "rice" and fl:
            reasons.append(f"Radar shows the field flooded around {fl['date']}, "
                           f"as for transplanted paddy.")
        return {**out, "status": "match",
                "headline": f"The satellite pattern matches {crop}.", "reasons": reasons}

    if today < w1 and len(seen) < MIN_OBS_WINDOW + 1:
        return {**out, "status": "too_early",
                "headline": f"Too early to confirm {crop}: its canopy should be full "
                            f"from {w0:%d %b %Y}.", "reasons": []}

    if len(seen) < MIN_OBS_WINDOW:
        return {**out, "status": "unclear",
                "headline": f"Not enough clear images during {window} to confirm "
                            f"{crop}.",
                "reasons": [f"{len(seen)} cloud-free image(s) in that window; "
                            f"{MIN_OBS_WINDOW} are needed."]}

    if peak >= WEAK_NDVI:
        return {**out, "status": "weak",
                "headline": f"Something is growing, but the canopy is thinner than a "
                            f"normal {crop} crop at this stage.",
                "reasons": [f"NDVI peaked at {peak:.2f} during {window}; a full "
                            f"canopy reads above {GREEN_NDVI}. A poor crop, a late "
                            f"one, or a different crop all look like this."]}

    alts = alternatives(ndvi, fl, crop, today)
    reasons = [f"No crop canopy during {window}, when {crop} should be at its "
               f"greenest (NDVI peaked at {peak:.2f})."]
    if out["green_months"]:
        reasons.append(f"The field was green in {out['green_months']}.")
    if fl:
        reasons.append(f"Radar shows standing water around {fl['date']}, which is "
                       f"how transplanted rice paddies look.")
    headline = f"This doesn't look like {crop}."
    if alts:
        headline += f" The pattern fits {_or(alts)} better."
    return {**out, "status": "mismatch", "headline": headline, "reasons": reasons,
            "looks_like": alts}


def alternatives(ndvi, fl, declared, today):
    """Crops whose most recent canopy window, inside the series, WAS green."""
    if not ndvi:
        return []
    first = ndvi[0][0]
    scored = []
    for c in ALL_CROPS:
        if c == declared:
            continue
        w0, w1 = peak_window(c, latest_sowing(c, today))
        if w0 < first:
            continue
        seen = [v for d, v in ndvi if w0 <= d <= min(w1, today)]
        if len(seen) >= MIN_OBS_WINDOW and max(seen) >= GREEN_NDVI:
            scored.append((c == "rice" and bool(fl), max(seen), c))
    if fl is False:                  # radar watched June-August and saw no flood
        scored = [t for t in scored if t[2] != "rice"]
    # Calendars overlap (rice/maize/bajra/jowar/cotton all peak Aug-Sep), so
    # more than three names is a season, not an answer.
    return [c for *_, c in sorted(scored, reverse=True)][:3]


def _or(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " or " + xs[-1]


# ---------------------------------------------------------------- live fetch
def land_cover(geom, start, end):
    """{dw class: fraction of the area} from the Dynamic World mode label."""
    import ee

    from app.fieldmask import DW_CLASSES, DW_COLLECTION
    from app.gee import with_retry

    dw = (ee.ImageCollection(DW_COLLECTION).filterBounds(geom)
          .filterDate(str(start), str(end)).select("label"))
    hist = ee.Dictionary(ee.Algorithms.If(
        dw.size().gt(0),
        dw.mode().reduceRegion(ee.Reducer.frequencyHistogram(), geom, 10,
                               maxPixels=int(1e8), bestEffort=True).get("label"),
        ee.Dictionary({})))
    raw = with_retry(lambda: hist.getInfo(), what="dynamic world land cover") or {}
    total = sum(raw.values())
    if not total:
        return None
    names = {str(v): k for k, v in DW_CLASSES.items()}
    return {names.get(str(int(float(k))), k): round(n / total, 3) for k, n in raw.items()}


def run(lat, lng, area_hectares, geojson, crop, sown, today=None):
    """Fetch a year of imagery for this field and return check()'s verdict."""
    from app.field import field_geometry, sentinel1_series, sentinel2_series
    from app.fieldmask import ee_region

    today = today or date.today()
    start, end = fetch_range(crop, sown, today)
    geom = ee_region(geojson) if geojson else field_geometry(lat, lng, area_hectares)
    s2 = sentinel2_series(None, None, None, start, end + timedelta(days=1), geom=geom)
    s1 = sentinel1_series(None, None, None, start, end + timedelta(days=1), geom=geom)
    cover = land_cover(geom, start, end)
    return check(s2, s1, cover, crop, sown, end)


# ---------------------------------------------------------------- self-check
def _series(points):
    """[(iso date, ndvi)] -> s2 rows."""
    return [{"date": d, "ndvi": v} for d, v in points]


def _year(profile, y0=2025):
    """Twice-monthly NDVI from {month: value}, Jul y0 to Jun y0+1."""
    rows = []
    for i in range(12):
        m = (6 + i) % 12 + 1
        y = y0 if m >= 7 else y0 + 1
        for day in (5, 20):
            rows.append((f"{y}-{m:02d}-{day:02d}", profile[m]))
    return _series(rows)


def demo():
    today = date(2026, 6, 30)
    rice_wheat = {7: .3, 8: .7, 9: .85, 10: .5, 11: .2, 12: .4, 1: .7, 2: .85, 3: .8,
                  4: .3, 5: .15, 6: .15}
    rice_only = {7: .3, 8: .7, 9: .85, 10: .5, 11: .2, 12: .15, 1: .15, 2: .15, 3: .15,
                 4: .15, 5: .15, 6: .15}
    turf = {m: .22 for m in range(1, 13)}
    orchard = {m: .62 for m in range(1, 13)}
    flooded = [{"date": "2025-07-10", "vv": -18.2}, {"date": "2025-08-01", "vv": -11.0}]
    dry = [{"date": "2025-07-10", "vv": -10.5}]
    crops = {"crops": .9, "bare": .1}

    r = check(_year(rice_wheat), dry, crops, "wheat", date(2025, 11, 15), today)
    assert r["status"] == "match", r

    # The user's case: rice grown, wheat declared.
    r = check(_year(rice_only), flooded, crops, "wheat", date(2025, 11, 15), today)
    assert r["status"] == "mismatch" and r["looks_like"][0] == "rice", r

    # Rice declared with a June sowing date entered under wheat's name: the
    # wheat calendar is used, so the summer canopy cannot pass as wheat.
    r = check(_year(rice_only), flooded, crops, "wheat", date(2025, 6, 25), today)
    assert r["status"] == "mismatch" and r["notes"], r

    r = check(_year(rice_only), flooded, crops, "rice", date(2025, 6, 25), today)
    assert r["status"] == "match" and len(r["reasons"]) == 2, r

    # No flood seen: rice is not offered as the alternative.
    r = check(_year(rice_only), dry, crops, "wheat", date(2025, 11, 15), today)
    assert r["status"] == "mismatch" and "rice" not in r["looks_like"], r

    r = check(_year(turf), dry, {"grass": .7, "built": .3}, "wheat", None, today)
    assert r["status"] == "not_cropland" and r["cover"] == "not_vegetated", r
    r = check(_year(orchard), dry, {"trees": .8, "crops": .2}, "wheat", None, today)
    assert r["status"] == "not_cropland" and r["cover"] == "permanent_green", r
    # Built-up per land cover, even with too few images for the NDVI test.
    r = check(_year(rice_wheat)[:6], dry, {"built": .8, "crops": .2}, "wheat", None, today)
    assert r["status"] == "not_cropland" and r["cover"] == "not_cropland", r

    r = check(_year(rice_wheat), dry, crops, "wheat", date(2025, 11, 15), date(2025, 12, 20))
    assert r["status"] == "too_early", r

    thin = {**rice_only, 1: .42, 2: .45, 3: .4}
    r = check(_year(thin), dry, crops, "wheat", date(2025, 11, 15), today)
    assert r["status"] == "weak", r

    assert sowing_plausible("wheat", date(2025, 11, 20))
    assert not sowing_plausible("wheat", date(2025, 6, 15))
    print("cropcheck self-check OK")


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) >= 4:
        lat, lng, crop = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
        sown = date.fromisoformat(sys.argv[4]) if len(sys.argv) > 4 else None
        print(json.dumps(run(lat, lng, 1.0, None, crop, sown), indent=2, default=str))
    else:
        demo()
