"""Temporal (in-season shape) features from a dated series of index values.

ONE implementation for training and serving. scripts/build_temporal_features.py
builds the district training rows with it, and app.main computes the same
columns for a farm at prediction time from that farm's own stored Sentinel-2
series -- so the two cannot drift apart by being written twice.

Moved here verbatim from scripts/build_temporal_features.py (which re-imports
it); see that script for the experiment's anti-leakage and missing-data notes.
"""
from app.crops import INDEX_FEATURES

# Three segments, not five. The segmentation has to be affordable in
# observations, and section 5's counts are what decide that: a rabi window is
# 105 days and Punjab's winter fog leaves single figures of usable dates in
# it, so cutting that into five parts produces segments that are empty more
# often than not. Five-way is computed alongside as *_q1.._q5 level means
# only, so the finer split can be measured rather than assumed.
SEGMENTS = ("early", "mid", "late")
N_FINE = 5

# A slope needs at least this many observations in the span. Two points give a
# slope through any pair of noisy values; it is a number, not a trend.
MIN_SLOPE_OBS = 3

def segment_of(day, start, end, n):
    """Which of n equal-length calendar parts of [start, end] `day` falls in.

    EQUAL CALENDAR PARTS, not equal observation counts. Splitting by count
    would make "early" mean a different number of days in a cloudy season than
    a clear one, so the same feature name would describe different points of
    the crop's life -- which is exactly the confusion the experiment is trying
    to remove.
    """
    span = (end - start).days
    if span <= 0:
        return 0
    i = int((day - start).days * n / span)
    return min(max(i, 0), n - 1)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _slope(points):
    """Least-squares slope in units per DAY, or None if too few points.

    Per day rather than per observation, because the observations are not
    evenly spaced -- a cloudy gap would otherwise compress into one step and
    read as a sudden change.
    """
    pts = [(x, y) for x, y in points if y is not None]
    if len(pts) < MIN_SLOPE_OBS:
        return None
    n = len(pts)
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    den = sum((x - mx) ** 2 for x, _ in pts)
    if den == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pts) / den


def temporal_features(obs, start, end):
    """The feature dict for one district-crop-season's observations."""
    out = {}
    span = max((end - start).days, 1)

    # ---- coverage, section 5 -------------------------------------------
    out["valid_observation_count"] = len(obs)
    seg_obs = {s: [] for s in SEGMENTS}
    for o in obs:
        seg_obs[SEGMENTS[segment_of(o["date"], start, end, len(SEGMENTS))]].append(o)
    for s in SEGMENTS:
        out["%s_observation_count" % s] = len(seg_obs[s])
    out["segments_covered"] = sum(1 for s in SEGMENTS if seg_obs[s])
    out["cloud_pct_mean"] = _round(_mean([o["cloud_pct"] for o in obs]))
    out["valid_px_mean"] = _round(_mean([float(o["valid_px"]) for o in obs]), 1)
    if obs:
        out["first_obs_doy_frac"] = _round((obs[0]["date"] - start).days / span)
        out["last_obs_doy_frac"] = _round((obs[-1]["date"] - start).days / span)
        gaps = [(b["date"] - a["date"]).days for a, b in zip(obs, obs[1:])]
        out["max_gap_days"] = max(gaps) if gaps else span
    else:
        out["first_obs_doy_frac"] = out["last_obs_doy_frac"] = None
        out["max_gap_days"] = span

    fine = {i: [] for i in range(N_FINE)}
    for o in obs:
        fine[segment_of(o["date"], start, end, N_FINE)].append(o)

    for k in INDEX_FEATURES:
        vals = [o[k] for o in obs if o[k] is not None]
        pts = [((o["date"] - start).days, o[k]) for o in obs if o[k] is not None]

        # ---- the baseline representation, recomputed HERE ---------------
        # Median over the same observations the temporal features are built
        # from. This is what makes section 13 a comparison of representations
        # rather than of reduction scales: the production model's own column
        # is a 100 m server-side composite, this is a 500 m median of daily
        # district means, and only one of those two is like-for-like with the
        # temporal features.
        out["%s_season_median" % k] = _round(_median(vals))

        # ---- level, section 4 -------------------------------------------
        for s in SEGMENTS:
            out["%s_%s_mean" % (k, s)] = _round(_mean([o[k] for o in seg_obs[s]]))
        for i in range(N_FINE):
            out["%s_q%d_mean" % (k, i + 1)] = _round(_mean([o[k] for o in fine[i]]))
        out["%s_peak" % k] = _round(max(vals)) if vals else None
        out["%s_min" % k] = _round(min(vals)) if vals else None

        # ---- shape ------------------------------------------------------
        out["%s_amplitude" % k] = (_round(max(vals) - min(vals)) if vals else None)
        e, m, l = (out["%s_%s_mean" % (k, s)] for s in SEGMENTS)
        out["%s_early_to_mid" % k] = _round(m - e) if None not in (e, m) else None
        out["%s_mid_to_late" % k] = _round(l - m) if None not in (m, l) else None
        out["%s_overall_change" % k] = _round(l - e) if None not in (e, l) else None

        # ---- growth: slope up to the peak, slope after it ---------------
        # Split at the peak OBSERVATION rather than at a calendar midpoint,
        # so a season that peaked early is not scored as though it declined
        # for half its length.
        if pts:
            pk = max(pts, key=lambda p: p[1])
            out["%s_peak_frac" % k] = _round(pk[0] / span)
            out["%s_growth_slope" % k] = _round(
                _slope([p for p in pts if p[0] <= pk[0]]), 6)
            out["%s_decline_slope" % k] = _round(
                _slope([p for p in pts if p[0] >= pk[0]]), 6)
        else:
            out["%s_peak_frac" % k] = None
            out["%s_growth_slope" % k] = out["%s_decline_slope" % k] = None

    return out


def _round(v, places=4):
    return None if v is None else round(v, places)


def feature_columns():
    """Every engineered column, in a fixed order."""
    cols = ["valid_observation_count"]
    cols += ["%s_observation_count" % s for s in SEGMENTS]
    cols += ["segments_covered", "cloud_pct_mean", "valid_px_mean",
             "first_obs_doy_frac", "last_obs_doy_frac", "max_gap_days"]
    for k in INDEX_FEATURES:
        cols.append("%s_season_median" % k)
        cols += ["%s_%s_mean" % (k, s) for s in SEGMENTS]
        cols += ["%s_q%d_mean" % (k, i + 1) for i in range(N_FINE)]
        cols += ["%s_peak" % k, "%s_min" % k, "%s_amplitude" % k,
                 "%s_early_to_mid" % k, "%s_mid_to_late" % k,
                 "%s_overall_change" % k, "%s_peak_frac" % k,
                 "%s_growth_slope" % k, "%s_decline_slope" % k]
    return cols



# Coverage/quality columns: how well the season was SEEN rather than what was
# seen. valid_px_mean among them is a district-identity proxy that inflated
# holdout R2 (docs/step11_temporal_experiment.md section 4), so models use the
# "veg_only" set below, which excludes the whole block.
COVERAGE = ("valid_observation_count", "early_observation_count",
            "mid_observation_count", "late_observation_count",
            "segments_covered", "cloud_pct_mean", "valid_px_mean",
            "first_obs_doy_frac", "last_obs_doy_frac", "max_gap_days")


def veg_columns():
    """The index-shape columns a model may use: feature_columns() minus COVERAGE."""
    return [c for c in feature_columns() if c not in COVERAGE]
