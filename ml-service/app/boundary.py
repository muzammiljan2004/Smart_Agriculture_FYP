"""Field boundary validation: the server-side check of a drawn polygon.

Pure Python -- no shapely, no Earth Engine, no database -- so every rule here is
asserted offline (tests/test_field_boundary.py) and the same numbers are
mirrored in frontend/src/lib/boundary.js (the test reads that file and fails if
they drift). The database re-checks validity, area and the Punjab envelope with
PostGIS; this module exists because the ml-service must never trust what it
reads either: a row can predate a constraint, and a service-role script can
write anything.

GeoJSON order is [longitude, latitude]. Everything else in this codebase is
(lat, lng). The single most likely bug in this feature is a transposed pair, so
validate() refuses a ring that only makes sense swapped and says so.
"""
from __future__ import annotations

import math

# ---------------------------------------------------------------- constants
MIN_AREA_HA = 0.05          # ~5 Sentinel-2 pixels; below this there is no field signal
MAX_AREA_HA = 500.0         # caps Earth Engine cost per request; also the DB CHECK
MAX_VERTICES = 200          # DB CHECK is on ST_NPoints, which counts the closing point
MIN_VERTICES = 3

# Punjab envelope, (lng_min, lat_min, lng_max, lat_max). The same box as
# PUNJAB_BBOX in frontend/src/lib/fieldloc.js, which the pin picker already
# uses to warn about a pin outside the 34 districts.
PUNJAB_BBOX = (69.0, 27.5, 75.5, 34.2)

# Earth radius for the spherical area. WGS84 equatorial, the value turf.js and
# OpenLayers use; PostGIS geography area uses the full spheroid and agrees to
# within ~0.3% at Punjab's latitude, well inside any field-size tolerance.
EARTH_R = 6378137.0


class BoundaryInvalid(ValueError):
    """A polygon that must not be stored or reduced over. The message is shown
    to the farmer, so it names the problem in their terms."""


def _ring(geojson):
    if not isinstance(geojson, dict):
        raise BoundaryInvalid("The boundary is not a GeoJSON object.")
    if geojson.get("type") == "Feature":
        geojson = geojson.get("geometry") or {}
    t = geojson.get("type")
    if t == "MultiPolygon":
        raise BoundaryInvalid("Draw one field at a time: the boundary must be a single polygon.")
    if t != "Polygon":
        raise BoundaryInvalid(f"The boundary must be a Polygon, not {t!r}.")
    rings = geojson.get("coordinates") or []
    if len(rings) != 1:
        raise BoundaryInvalid("The boundary must be one outline with no holes.")
    ring = rings[0]
    try:
        ring = [(float(p[0]), float(p[1])) for p in ring]
    except (TypeError, ValueError, IndexError):
        raise BoundaryInvalid("The boundary has a corner that is not a number pair.") from None
    if any(not (math.isfinite(x) and math.isfinite(y)) for x, y in ring):
        raise BoundaryInvalid("The boundary has a corner that is not a finite number.")
    return ring


def _dedupe(ring):
    """Drop consecutive duplicate corners (a double tap), keep the closing one."""
    out = [ring[0]]
    for p in ring[1:]:
        if p != out[-1]:
            out.append(p)
    return out


def _in_box(x, y, box=PUNJAB_BBOX):
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _orient(a, b, c):
    v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return 0 if abs(v) < 1e-15 else (1 if v > 0 else -1)


def _on_seg(a, b, p):
    return (min(a[0], b[0]) <= p[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= p[1] <= max(a[1], b[1]))


def _cross(p1, p2, q1, q2):
    o1, o2, o3, o4 = _orient(p1, p2, q1), _orient(p1, p2, q2), _orient(q1, q2, p1), _orient(q1, q2, p2)
    if o1 != o2 and o3 != o4:
        return True
    return ((o1 == 0 and _on_seg(p1, p2, q1)) or (o2 == 0 and _on_seg(p1, p2, q2))
            or (o3 == 0 and _on_seg(q1, q2, p1)) or (o4 == 0 and _on_seg(q1, q2, p2)))


def self_intersects(ring) -> bool:
    """True if any two NON-adjacent edges of the closed ring touch.

    O(n^2) over at most MAX_VERTICES edges -- 20,000 pair checks, microseconds.
    """
    n = len(ring) - 1                         # edges; ring[-1] == ring[0]
    edges = [(ring[i], ring[i + 1]) for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            if j == i + 1 or (i == 0 and j == n - 1):
                continue                      # neighbours share a corner by design
            if _cross(*edges[i], *edges[j]):
                return True
    return False


def geodesic_area_ha(ring) -> float:
    """Area on the sphere (Chamberlain & Duquette 2007), in hectares.

    `ring` is closed, [lng, lat] degrees. The same formula as
    frontend/src/lib/boundary.js geodesicAreaHa, so the live area a farmer
    sees while drawing is the number the server checks.
    """
    rad = math.pi / 180
    s = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        s += (x2 - x1) * rad * (2 + math.sin(y1 * rad) + math.sin(y2 * rad))
    return abs(s * EARTH_R * EARTH_R / 2) / 10_000


def centroid(ring):
    """(lat, lng) area centroid. Planar in degrees, exact enough for one field.

    Returns lat FIRST, like every other coordinate pair outside GeoJSON here.

    Computed RELATIVE TO THE FIRST CORNER. In raw degrees the shoelace terms
    are products like 73.9 * 31.8 that cancel to a field-sized difference,
    and that cancellation cost ~0.3 m on a 4 ha field -- more on a smaller one.
    """
    ox, oy = ring[0]
    a = cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        x1, y1, x2, y2 = x1 - ox, y1 - oy, x2 - ox, y2 - oy
        f = x1 * y2 - x2 * y1
        a += f
        cx += (x1 + x2) * f
        cy += (y1 + y2) * f
    if abs(a) < 1e-24:
        xs, ys = zip(*ring[:-1])
        return sum(ys) / len(ys), sum(xs) / len(xs)
    return oy + cy / (3 * a), ox + cx / (3 * a)


def validate(geojson) -> dict:
    """{"ring", "area_ha", "lat", "lng", "n_vertices"} or BoundaryInvalid."""
    ring = _ring(geojson)
    if len(ring) < 2 or ring[0] != ring[-1]:
        raise BoundaryInvalid("The boundary is not closed: its last corner must repeat the first.")
    ring = _dedupe(ring)
    n = len(ring) - 1
    if n < MIN_VERTICES:
        raise BoundaryInvalid(f"A field needs at least {MIN_VERTICES} corners; this has {n}.")
    if n > MAX_VERTICES:
        raise BoundaryInvalid(f"The boundary has {n} corners; the limit is {MAX_VERTICES}. "
                              "Trace the field with fewer points.")

    inside = all(_in_box(x, y) for x, y in ring)
    if not inside:
        swapped = all(_in_box(y, x) for x, y in ring)
        if swapped:
            raise BoundaryInvalid(
                "The coordinates look swapped: GeoJSON is [longitude, latitude], and these "
                "only fall inside Punjab read the other way round.")
        raise BoundaryInvalid("The field is outside Punjab. Soil, imagery and the yield "
                              "model only cover the 34 Punjab districts.")

    if self_intersects(ring):
        raise BoundaryInvalid("The boundary crosses itself. Redraw it so the outline "
                              "does not cross over its own edges.")

    area = geodesic_area_ha(ring)
    if area < MIN_AREA_HA:
        raise BoundaryInvalid(f"The field is {area:.3f} ha; the minimum is {MIN_AREA_HA} ha "
                              f"(about {MIN_AREA_HA * 2.471:.2f} acres).")
    if area > MAX_AREA_HA:
        raise BoundaryInvalid(f"The field is {area:,.0f} ha; the maximum is {MAX_AREA_HA:.0f} ha. "
                              "Draw a single field, not a whole holding.")

    lat, lng = centroid(ring)
    return {"ring": ring, "area_ha": round(area, 4), "lat": lat, "lng": lng, "n_vertices": n}


def to_geojson(ring):
    return {"type": "Polygon", "coordinates": [[list(p) for p in ring]]}
