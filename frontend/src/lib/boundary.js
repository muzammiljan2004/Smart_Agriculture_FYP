/* Field boundary checks, run live while the farmer draws.
 *
 * The browser mirror of ml-service/app/boundary.py, with the same numbers --
 * tests/test_field_boundary.py reads this file and fails if they drift -- and
 * the database re-checks the same limits in the field_boundaries migration.
 * This copy exists for the message on screen, not for safety: the server and
 * the database are what refuse.
 *
 * Rings are GeoJSON: closed, [lng, lat]. Leaflet hands out {lat, lng}; the
 * conversion happens once, in ringFromLatLngs, and nowhere else.
 */
import { PUNJAB_BBOX } from './fieldloc.js'

export const MIN_AREA_HA = 0.05
export const MAX_AREA_HA = 500
export const MAX_VERTICES = 200
export const MIN_VERTICES = 3
export const EARTH_R = 6378137
export const HA_PER_ACRE = 0.40468564224

export const haToAcres = (ha) => ha / HA_PER_ACRE

/** Spherical polygon area (Chamberlain & Duquette 2007), hectares.
 *  Same formula as boundary.py geodesic_area_ha. */
export function geodesicAreaHa(ring) {
  const rad = Math.PI / 180
  let s = 0
  for (let i = 0; i < ring.length - 1; i++) {
    const [x1, y1] = ring[i], [x2, y2] = ring[i + 1]
    s += (x2 - x1) * rad * (2 + Math.sin(y1 * rad) + Math.sin(y2 * rad))
  }
  return Math.abs(s * EARTH_R * EARTH_R / 2) / 10000
}

/** {lat, lng} area centroid, planar in degrees -- exact enough for one field.
 *  Relative to the first corner, as in boundary.py, to avoid the cancellation
 *  that raw degrees suffer (~0.3 m on a 4 ha field). */
export function centroid(ring) {
  const [ox, oy] = ring[0]
  let a = 0, cx = 0, cy = 0
  for (let i = 0; i < ring.length - 1; i++) {
    const x1 = ring[i][0] - ox, y1 = ring[i][1] - oy
    const x2 = ring[i + 1][0] - ox, y2 = ring[i + 1][1] - oy
    const f = x1 * y2 - x2 * y1
    a += f; cx += (x1 + x2) * f; cy += (y1 + y2) * f
  }
  if (Math.abs(a) < 1e-24) {
    const pts = ring.slice(0, -1)
    return { lat: pts.reduce((s, p) => s + p[1], 0) / pts.length,
             lng: pts.reduce((s, p) => s + p[0], 0) / pts.length }
  }
  return { lat: oy + cy / (3 * a), lng: ox + cx / (3 * a) }
}

const orient = (a, b, c) => {
  const v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
  return Math.abs(v) < 1e-15 ? 0 : v > 0 ? 1 : -1
}
const onSeg = (a, b, p) =>
  Math.min(a[0], b[0]) <= p[0] && p[0] <= Math.max(a[0], b[0])
  && Math.min(a[1], b[1]) <= p[1] && p[1] <= Math.max(a[1], b[1])
function cross(p1, p2, q1, q2) {
  const o1 = orient(p1, p2, q1), o2 = orient(p1, p2, q2)
  const o3 = orient(q1, q2, p1), o4 = orient(q1, q2, p2)
  if (o1 !== o2 && o3 !== o4) return true
  return (o1 === 0 && onSeg(p1, p2, q1)) || (o2 === 0 && onSeg(p1, p2, q2))
    || (o3 === 0 && onSeg(q1, q2, p1)) || (o4 === 0 && onSeg(q1, q2, p2))
}

/** True if any two non-adjacent edges of the closed ring touch. */
export function selfIntersects(ring) {
  const n = ring.length - 1
  for (let i = 0; i < n; i++) {
    for (let j = i + 1; j < n; j++) {
      if (j === i + 1 || (i === 0 && j === n - 1)) continue
      if (cross(ring[i], ring[i + 1], ring[j], ring[j + 1])) return true
    }
  }
  return false
}

const inBox = (lng, lat) =>
  lng >= PUNJAB_BBOX.minLng && lng <= PUNJAB_BBOX.maxLng
  && lat >= PUNJAB_BBOX.minLat && lat <= PUNJAB_BBOX.maxLat

/** Closed GeoJSON ring from Leaflet latlngs (one ring, no holes). */
export function ringFromLatLngs(latlngs) {
  const ring = latlngs.map((p) => [p.lng, p.lat])
  if (ring.length && (ring[0][0] !== ring.at(-1)[0] || ring[0][1] !== ring.at(-1)[1])) {
    ring.push([...ring[0]])
  }
  return ring
}

/** {ok, errors, areaHa, centroid, vertices}. `errors` are farmer-facing. */
export function validateBoundary(geojson) {
  const errors = []
  const ring = geojson?.type === 'Polygon' && geojson.coordinates?.length === 1
    ? geojson.coordinates[0] : null
  if (!ring) {
    return { ok: false, errors: ['Draw one outline around the field, with no holes.'],
             areaHa: null, centroid: null, vertices: 0 }
  }
  const closed = ring.length > 1
    && ring[0][0] === ring.at(-1)[0] && ring[0][1] === ring.at(-1)[1]
  const dedup = ring.filter((p, i) => i === 0 || p[0] !== ring[i - 1][0] || p[1] !== ring[i - 1][1])
  const vertices = closed ? dedup.length - 1 : dedup.length
  if (!closed) errors.push('The outline is not closed: finish it on the first corner.')
  if (vertices < MIN_VERTICES) errors.push(`A field needs at least ${MIN_VERTICES} corners.`)
  if (vertices > MAX_VERTICES) {
    errors.push(`The outline has ${vertices} corners; the limit is ${MAX_VERTICES}.`)
  }
  if (!closed || vertices < MIN_VERTICES) {
    return { ok: false, errors, areaHa: null, centroid: null, vertices }
  }

  if (!dedup.every(([x, y]) => inBox(x, y))) {
    errors.push(dedup.every(([x, y]) => inBox(y, x))
      ? 'The coordinates look swapped (latitude and longitude reversed).'
      : 'The field is outside Punjab. Imagery and the yield model only cover Punjab.')
  }
  if (selfIntersects(dedup)) {
    errors.push('The outline crosses itself. Move the corners so the edges do not cross.')
  }
  const areaHa = geodesicAreaHa(dedup)
  if (areaHa < MIN_AREA_HA) {
    errors.push(`Too small: ${areaHa.toFixed(3)} ha. The minimum is ${MIN_AREA_HA} ha `
      + `(about ${haToAcres(MIN_AREA_HA).toFixed(2)} acres).`)
  }
  if (areaHa > MAX_AREA_HA) {
    errors.push(`Too large: ${Math.round(areaHa)} ha. The maximum is ${MAX_AREA_HA} ha — `
      + 'draw one field, not the whole holding.')
  }
  return { ok: errors.length === 0, errors, areaHa, centroid: centroid(dedup), vertices }
}
