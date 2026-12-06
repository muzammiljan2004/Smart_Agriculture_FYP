/* In-browser fakes for Supabase (auth + PostgREST) and ml-service.
 *
 * Every request the app makes is answered here; anything else on the network
 * (map tiles, fonts) gets an empty response, so tests are deterministic and
 * offline apart from localhost. State lives in a plain object per test.
 */
const SB = 'http://supabase.test'
const API = 'http://api.test'

const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url')

export function jwt(sub, role = 'authenticated') {
  const exp = Math.floor(Date.now() / 1000) + 3600
  return `${b64({ alg: 'HS256', typ: 'JWT' })}.${b64({ sub, role, exp, aud: 'authenticated' })}.c2ln`
}

export function newState(over = {}) {
  return {
    users: { 'farmer@example.invalid': { id: 'u-farmer', password: 'Passw0rd!x' } },
    tables: { farms: [], gov_profiles: [], research_profiles: [], alerts: [],
              predictions: [], dataset_versions: [], model_runs: [],
              // Reference rows the migrations seed in every real database.
              gov_districts: [{ id: 'd-1', name: 'Okara', province: 'Punjab', geom: null },
                              { id: 'd-2', name: 'Sheikhupura', province: 'Punjab', geom: null }],
              gov_crops: [{ id: 'c-1', name: 'wheat', category: 'cereal', season: 'rabi' }],
              gov_seasons: [{ id: 's-1', label: '2024-25', start_date: '2024-11-01',
                              end_date: '2025-05-31' }] },
    calls: [],
    ...over,
  }
}

function session(user) {
  return {
    access_token: jwt(user.id), token_type: 'bearer', expires_in: 3600,
    expires_at: Math.floor(Date.now() / 1000) + 3600, refresh_token: 'refresh-' + user.id,
    user: { id: user.id, aud: 'authenticated', role: 'authenticated', email: user.email,
            app_metadata: {}, user_metadata: {}, created_at: '2026-01-01T00:00:00Z' },
  }
}

const json = (route, status, body, headers = {}) =>
  route.fulfill({ status, contentType: 'application/json', headers,
                  body: body === undefined ? '' : JSON.stringify(body) })

function eqFilters(url) {
  const out = []
  for (const [k, v] of url.searchParams) {
    if (['select', 'order', 'limit', 'offset', 'on_conflict', 'columns'].includes(k)) continue
    if (v.startsWith('eq.')) out.push([k, v.slice(3)])
  }
  return out
}

export const PREDICTION = {
  predicted_yield: 3.42, confidence_interval: [3.1, 3.7], unit: 't/ha',
  model_used: 'RandomForest-e2e', crop_type: 'wheat', model_status: 'preliminary',
  caveats: ['No wheat yield records for Sheikhupura yet - district comparison and trend are unavailable.'],
  district_average: null, vs_district_pct: null, trend: [], trend_pct: null,
  features: { ndvi: 0.72, evi: 0.5, ndwi: 0.21, savi: 0.47, nbr: 0.41 },
  feature_date: '2026-02-20', alerts: [], growth: null, area: null,
}

function series(n = 12) {
  return Array.from({ length: n }, (_, i) => {
    const d = new Date(Date.UTC(2025, 11, 1 + i * 10)).toISOString().slice(0, 10)
    const v = +(0.2 + 0.05 * i).toFixed(3)
    return { date: d, ndvi: v, evi: v * 0.7, ndwi: 0.2, savi: v * 0.65, nbr: 0.4, vv: null,
             vh: null, cloud_pct: 3, valid_px: 150, source: 'S2', feature_geometry: 'point' }
  })
}

const MIN_PDF = '%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages' +
  '/Kids[]/Count 0>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF'

export async function installMocks(page, state) {
  // Unknown hosts (tiles, fonts, CDNs): empty but successful.
  await page.route(/^https?:\/\/(?!127\.0\.0\.1|localhost|supabase\.test|api\.test)/,
    (route) => {
      const t = route.request().resourceType()
      if (t === 'image') {
        return route.fulfill({ status: 200, contentType: 'image/png',
          body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=', 'base64') })
      }
      if (t === 'stylesheet') return route.fulfill({ status: 200, contentType: 'text/css', body: '' })
      if (t === 'font') return route.fulfill({ status: 200, contentType: 'font/woff2', body: '' })
      return route.fulfill({ status: 204, body: '' })
    })

  await page.route(`${SB}/auth/v1/**`, async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    state.calls.push(['auth', req.method(), url.pathname])
    const body = req.postDataJSON?.() ?? {}
    if (url.pathname.endsWith('/token')) {
      const u = state.users[body.email]
      if (!u || u.password !== body.password) {
        return json(route, 400, { error: 'invalid_grant', error_description: 'Invalid login credentials',
                                  msg: 'Invalid login credentials', code: 'invalid_credentials' })
      }
      return json(route, 200, session({ ...u, email: body.email }))
    }
    if (url.pathname.endsWith('/signup')) {
      const id = 'u-' + Math.random().toString(36).slice(2, 8)
      state.users[body.email] = { id, password: body.password }
      return json(route, 200, session({ id, email: body.email }))
    }
    if (url.pathname.endsWith('/logout')) return route.fulfill({ status: 204, body: '' })
    if (url.pathname.endsWith('/user')) {
      const auth = req.headers().authorization ?? ''
      const sub = JSON.parse(Buffer.from(auth.split('.')[1] ?? 'e30', 'base64url').toString()).sub
      return json(route, 200, { id: sub, aud: 'authenticated', role: 'authenticated' })
    }
    return json(route, 200, {})
  })

  await page.route(`${SB}/rest/v1/**`, async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    const table = url.pathname.split('/rest/v1/')[1]
    state.calls.push(['rest', req.method(), table])
    if (table.startsWith('rpc/')) return json(route, 200, null)
    const rows = (state.tables[table] ??= [])
    const wantsObject = (req.headers().accept ?? '').includes('vnd.pgrst.object')

    if (req.method() === 'GET' || req.method() === 'HEAD') {
      let hits = rows
      for (const [k, v] of eqFilters(url)) hits = hits.filter((r) => String(r[k]) === v)
      if (wantsObject) {
        return hits.length === 1 ? json(route, 200, hits[0])
          : json(route, 406, { code: 'PGRST116', details: `Results contain ${hits.length} rows`,
                               message: 'JSON object requested, multiple (or no) rows returned' })
      }
      return json(route, 200, hits, { 'Content-Range': `0-${Math.max(0, hits.length - 1)}/${hits.length}` })
    }
    if (req.method() === 'POST') {
      const payload = req.postDataJSON()
      const items = (Array.isArray(payload) ? payload : [payload]).map((p) => ({
        id: `${table}-${rows.length + 1}`, created_at: new Date().toISOString(),
        owner_id: 'u-farmer', ...p }))
      rows.push(...items)
      return json(route, 201, wantsObject ? items[0] : items)
    }
    if (req.method() === 'PATCH') {
      const patch = req.postDataJSON()
      let hits = rows
      for (const [k, v] of eqFilters(url)) hits = hits.filter((r) => String(r[k]) === v)
      hits.forEach((r) => Object.assign(r, patch))
      return json(route, 200, wantsObject ? hits[0] : hits)
    }
    if (req.method() === 'DELETE') return json(route, 200, [])
    return json(route, 200, [])
  })

  await page.route(`${API}/**`, async (route) => {
    const req = route.request()
    const p = new URL(req.url()).pathname
    state.calls.push(['api', req.method(), p])
    if (p === '/health') return json(route, 200, { status: 'ok', trained_crops: ['wheat', 'rice', 'maize'] })
    if (p.endsWith('/predict')) return json(route, 200, PREDICTION)
    if (p.endsWith('/summary')) {
      return json(route, 200, { farm_id: 'x', predicted_yield: PREDICTION.predicted_yield,
                                unit: 't/ha', model_used: PREDICTION.model_used,
                                predicted_at: '2026-02-20T00:00:00Z', alerts: [], growth: null })
    }
    if (p.endsWith('/timeseries')) {
      return json(route, 200, { farm_id: 'x', count: 12, series: series(), feature_geometry: 'point',
                                area_hectares: 2, area_assumed: false, mask: null })
    }
    if (p.endsWith('/suitability')) {
      return json(route, 200, { farm_id: 'x', district: 'Sheikhupura', current_crop: 'wheat',
        land: { texture: 'loam', ph: 7.8, sand_pct: 38, clay_pct: 22, annual_rain_mm: 520,
                water_source: 'canal_and_tubewell', salinity_flag: 'none' },
        thresholds_unverified: [], results: [{ crop: 'wheat', suitability: 'S1', label: 'highly suitable',
          limitations: [], rotation: null, sowing: null }] })
    }
    if (p.endsWith('/crop-check')) {
      return json(route, 200, { status: 'match', headline: 'The satellite pattern matches wheat.',
                                reasons: [], notes: [], observations: 30, range: null })
    }
    if (p.endsWith('/report')) {
      return route.fulfill({ status: 200, contentType: 'application/pdf', body: MIN_PDF,
        headers: { 'Content-Disposition': 'attachment; filename="report.pdf"' } })
    }
    if (p.endsWith('/lifecycle')) {
      return json(route, 200, { observed_phase: 'vegetative', observed_reason: '', current_ndvi: 0.7,
        agreement: null, agreement_note: null, fallow: { is_fallow: false, fallow_since: null, fallow_days: null },
        emergence: { detected: false, emerged_on: null, days_since: null, after_clearance: false },
        observations: 12, cycle_count: 1 })
    }
    if (p.endsWith('/harvest')) return json(route, 200, { status: 'not_harvested', cycles: [], confidence: 0 })
    if (p.endsWith('/landsat')) return json(route, 200, { count: 0, series: [], merged_ndvi: [] })
    if (p === '/research/datasets') {
      const row = { id: 'ds-new', description: 'e2e', record_count: 2, schema_validated: true,
                    storage_path: 'research/e2e.csv', created_at: new Date().toISOString() }
      state.tables.dataset_versions.push(row)
      return json(route, 200, { dataset_version: row, record_count: 2, notes: [] })
    }
    if (p.endsWith('/start')) return json(route, 200, { started: true, job_status: 'running' })
    return json(route, 404, { detail: `no mock for ${p}` })
  })
}

export async function signIn(page, email = 'farmer@example.invalid', password = 'Passw0rd!x') {
  // The three portals label these differently ("Email", "Official email"), so
  // select by input type rather than by wording.
  await page.locator('form input[type="email"]').fill(email)
  await page.locator('form input[autocomplete$="password"], form input[type="password"]').first().fill(password)
  await page.locator('form').getByRole('button', { name: /^(Log in|Sign in)$/ }).click()
}

export function farm(over = {}) {
  return { id: 'farm-1', owner_id: 'u-farmer', farmer_name: 'Aslam', district: 'Sheikhupura',
           crop_type: 'wheat', season: 'rabi', gps_lat: 31.7, gps_lng: 73.98, area_hectares: 2,
           planting_date: '2025-11-15', water_source: 'canal_and_tubewell', salinity_flag: 'none',
           last_crop: 'rice', harvest_confirmed: false, actual_harvest_date: null,
           polygon_geojson: null, area_ha: null, boundary_source: 'point',
           created_at: '2026-01-01T00:00:00Z', ...over }
}

/** Collect console errors and page crashes for the console-error check. */
export function watchConsole(page) {
  const errors = []
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })
  page.on('pageerror', (e) => errors.push(String(e)))
  return errors
}
