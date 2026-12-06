/** District boundaries for the maps.
 *
 * Real administrative polygons: FAO GAUL 2015 level 2, the same boundaries the
 * ML service reduces satellite imagery over (app/gee.py get_district_geometry),
 * exported once from Earth Engine into ../data/punjab_districts.json, outer
 * ring only, simplified to 500 m. GAUL 2015 has 34 Punjab districts -- before
 * Nankana Sahib and Chiniot were split from Sheikhupura and Jhang -- which is
 * exactly the 34 gov_districts holds, because the yield series uses them too.
 *
 * Static rather than read from gov_districts.geom: boundaries do not change,
 * and a 122 KB asset needs no migration, no query and no PostGIS-to-GeoJSON
 * step. To regenerate, re-run the export (simplify 500 m, dissolve the
 * province outline at 800 m) and overwrite the JSON.
 */
import BOUNDARIES from '../data/punjab_districts.json' with { type: 'json' }

/** Punjab bounds, for the initial map fit. [[S,W],[N,E]] in Leaflet order. */
export const PUNJAB_BOUNDS = [[27.6, 69.4], [34.1, 75.5]]

/** Province outline, [lat, lng], dissolved from the district polygons. */
export const OUTLINE_LATLNG = BOUNDARIES.outline

/** District headquarters: [name, lon, lat, labelOnMap]. Label positions and
 *  each district's lat/lon; the shapes come from the boundary file. */
const SITES = [
  ['Rawalpindi', 73.05, 33.6, 1], ['Attock', 72.35, 33.77], ['Chakwal', 72.85, 32.93],
  ['Jhelum', 73.73, 32.93], ['Gujrat', 74.07, 32.57], ['Mandi Bahauddin', 73.5, 32.58],
  ['Sialkot', 74.53, 32.5], ['Narowal', 74.75, 32.15], ['Gujranwala', 74.18, 32.16, 1],
  ['Hafizabad', 73.69, 32.07], ['Sheikhupura', 73.98, 31.71],
  ['Lahore', 74.34, 31.52, 1], ['Kasur', 74.3, 31.05], ['Okara', 73.45, 30.81],
  ['Pakpattan', 73.4, 30.35], ['Sahiwal', 73.1, 30.66, 1], ['Faisalabad', 73.07, 31.42, 1],
  ['Toba Tek Singh', 72.48, 30.97], ['Jhang', 72.3, 31.27],
  ['Sargodha', 72.67, 32.08, 1], ['Khushab', 72.35, 32.3], ['Mianwali', 71.55, 32.58],
  ['Bhakkar', 71.07, 31.63], ['Layyah', 70.95, 30.96], ['Muzaffargarh', 71.2, 30.07],
  ['Dera Ghazi Khan', 70.63, 30.05, 1], ['Rajanpur', 70.33, 29.1], ['Multan', 71.47, 30.2, 1],
  ['Lodhran', 71.63, 29.54], ['Khanewal', 71.93, 30.3], ['Vehari', 72.35, 30.04],
  ['Bahawalnagar', 73.25, 29.99], ['Bahawalpur', 71.67, 29.4, 1],
  ['Rahim Yar Khan', 70.3, 28.42, 1],
]

/** The five main rivers, for orientation on the map. [name, [[lon,lat],...]]. */
export const RIVERS = [
  ['Indus', [[71.55, 32.95], [71.55, 32.3], [71.3, 31.6], [71.0, 31.0], [70.8, 30.5],
             [70.7, 29.8], [70.4, 29.0], [70.0, 28.3], [69.7, 27.8]]],
  ['Jhelum', [[73.72, 32.95], [73.2, 32.55], [72.7, 32.1], [72.3, 31.55], [72.15, 31.15]]],
  ['Chenab', [[74.45, 32.7], [74.0, 32.4], [73.7, 32.3], [73.0, 31.8], [72.15, 31.15],
              [71.5, 30.4], [71.0, 29.35]]],
  ['Ravi', [[75.0, 32.3], [74.5, 31.8], [74.3, 31.6], [73.4, 31.0], [72.4, 30.5], [71.8, 30.4]]],
  ['Sutlej', [[74.5, 31.1], [73.9, 30.2], [73.0, 29.7], [72.2, 29.4], [71.0, 29.3]]],
]

const CELLS = SITES
  .filter((s) => BOUNDARIES.districts[s[0]])
  .map((s) => ({
    name: s[0],
    lon: s[1],
    lat: s[2],
    label: Boolean(s[3]),
    poly: BOUNDARIES.districts[s[0]],   // [lat, lng] outer ring
  }))

const BY_NAME = new Map(CELLS.map((c) => [c.name, c]))

/**
 * Cells for the districts given, in the order given.
 *
 * `rows` are gov_districts rows (or anything carrying `name`). A district with
 * no cell is dropped rather than guessed at -- a map is the one place where
 * inventing a location is indefensible, because the reader will believe it.
 */
export function districtCells(rows) {
  return rows
    .map((r) => {
      const cell = BY_NAME.get(r.name)
      return cell ? { ...r, ...cell } : null
    })
    .filter(Boolean)
}

/** Districts in gov_districts that this file has no geometry for. Surfaced on
 *  the map so a missing district is visible rather than silently absent. */
export const missingGeometry = (rows) =>
  rows.filter((r) => !BY_NAME.has(r.name)).map((r) => r.name)
