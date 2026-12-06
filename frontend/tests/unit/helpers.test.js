import { describe, expect, it } from 'vitest'
import { inPunjab, PUNJAB_BBOX, round5 } from '../../src/lib/fieldloc.js'

describe('Punjab bounds', () => {
  it.each([
    [31.70, 73.98, true],                       // Sheikhupura
    [PUNJAB_BBOX.minLat, PUNJAB_BBOX.minLng, true],
    [PUNJAB_BBOX.maxLat, PUNJAB_BBOX.maxLng, true],
    [24.86, 67.00, false],                      // Karachi
    [28.61, 77.21, false],                      // Delhi
    [73.98, 31.70, false],                      // lat/lng swapped
    [NaN, 73, false],
    [Infinity, 73, false],
  ])('inPunjab(%s, %s) = %s', (lat, lng, want) => {
    expect(inPunjab(lat, lng)).toBe(want)
  })

  it('rounds to ~1 m', () => {
    expect(round5(31.123456789)).toBe(31.12346)
  })
})

describe('shared download helper', () => {
  // The PDF download is pasted into three pages (DashboardPage, ReportsPage,
  // YieldPredictionPage) and only one copy reads the error detail -- see the
  // audit, section 4. There is no shared helper to unit-test until one is
  // extracted; the Playwright PDF flow covers the page that farmers use.
  it.todo('extract the duplicated downloadReport into one helper, then test it here')
})
