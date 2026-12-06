/* The live field-boundary checks the farmer sees while drawing.
 *
 * Run: node scripts/boundary-selfcheck.mjs
 *
 * Mirrors ml-service/tests/test_field_boundary.py case for case, against
 * src/lib/boundary.js: the same outlines must be accepted or refused in the
 * browser as on the server, or the form would let through what the server
 * then rejects (or block what it would accept).
 */
import assert from 'node:assert/strict'
import {
  EARTH_R, MAX_VERTICES, centroid, geodesicAreaHa, haToAcres, ringFromLatLngs,
  selfIntersects, validateBoundary,
} from '../src/lib/boundary.js'

const fails = []
const check = (ok, msg) => {
  console.log(`  ${ok ? 'ok  ' : 'FAIL'} ${msg}`)
  if (!ok) fails.push(msg)
}
const square = (x0 = 73.9, y0 = 31.8, d = 0.002) => ({
  type: 'Polygon',
  coordinates: [[[x0, y0], [x0 + d, y0], [x0 + d, y0 + d], [x0, y0 + d], [x0, y0]]],
})
const refused = (g, word) => {
  const v = validateBoundary(g)
  return !v.ok && v.errors.some((e) => e.toLowerCase().includes(word.toLowerCase()))
}

console.log('validation')
const ok = validateBoundary(square())
check(ok.ok && ok.vertices === 4 && ok.areaHa > 3.5 && ok.areaHa < 4.5, 'a 4 ha square is accepted')
const [x, y, d] = [73.9, 31.8, 0.002]
check(refused({ type: 'Polygon', coordinates: [[[x, y], [x + d, y + d], [x + d, y], [x, y + d], [x, y]]] },
  'crosses itself'), 'a bow-tie is refused as self-intersecting')
check(refused(square(73.9, 31.8, 0.0001), 'too small'), 'a 0.01 ha field is too small')
check(refused(square(73.9, 31.8, 0.03), 'too large'), 'a 950 ha field is too large')
check(refused(square(67, 25), 'outside Punjab'), 'a field in Sindh is outside Punjab')
const open = square(); open.coordinates[0].pop()
check(refused(open, 'not closed'), 'an open ring is refused')
const swapped = square(); swapped.coordinates[0] = swapped.coordinates[0].map(([a, b]) => [b, a])
check(refused(swapped, 'swapped'), 'lat/lon order is detected')
check(refused({ type: 'MultiPolygon', coordinates: [] }, 'one outline'), 'a MultiPolygon is refused')
const holed = square(); holed.coordinates.push(holed.coordinates[0])
check(refused(holed, 'one outline'), 'a polygon with a hole is refused')
check(refused({ type: 'Polygon', coordinates: [[[x, y], [x + d, y], [x, y]]] }, 'at least 3'),
  'two corners is not a field')
const n = MAX_VERTICES + 5
const ring = Array.from({ length: n }, (_, i) =>
  [73.9 + 0.003 * Math.cos(2 * Math.PI * i / n), 31.8 + 0.003 * Math.sin(2 * Math.PI * i / n)])
check(refused({ type: 'Polygon', coordinates: [[...ring, ring[0]]] }, 'limit'), 'too many corners')

console.log('\ngeometry')
const [x0, y0, dx, dy] = [73.9, 31.8, 0.01, 0.008]
const rect = [[x0, y0], [x0 + dx, y0], [x0 + dx, y0 + dy], [x0, y0 + dy], [x0, y0]]
const rad = Math.PI / 180
const exact = EARTH_R ** 2 * dx * rad * (Math.sin((y0 + dy) * rad) - Math.sin(y0 * rad)) / 10000
check(Math.abs(geodesicAreaHa(rect) - exact) / exact < 1e-9, 'area matches the exact spherical rectangle')
check(Math.abs(geodesicAreaHa([...rect].reverse()) - exact) / exact < 1e-9, 'orientation does not matter')
const c = centroid(square().coordinates[0])
check(Math.abs(c.lat - 31.801) < 1e-9 && Math.abs(c.lng - 73.901) < 1e-9, 'centroid of a square is its centre')
check(!selfIntersects(rect), 'a rectangle does not self-intersect')
check(Math.abs(haToAcres(1) - 2.4710538) < 1e-6, '1 ha = 2.471 acres')

console.log('\nleaflet conversion')
const r = ringFromLatLngs([{ lat: 31.8, lng: 73.9 }, { lat: 31.8, lng: 73.902 }, { lat: 31.802, lng: 73.902 }])
check(r[0][0] === 73.9 && r[0][1] === 31.8, 'GeoJSON order is [lng, lat]')
check(r.length === 4 && r[3][0] === r[0][0] && r[3][1] === r[0][1], 'the ring is closed')

assert.equal(typeof validateBoundary, 'function')
console.log(fails.length ? `\n${fails.length} CHECK(S) FAILED` : '\nALL CHECKS PASSED')
process.exit(fails.length ? 1 : 0)
