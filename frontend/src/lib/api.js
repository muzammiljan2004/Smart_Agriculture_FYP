import { supabase } from '../supabase'

export const API = import.meta.env.VITE_ML_API_URL

/** Bearer header for the FastAPI service.
 *
 * The API runs on the service_role key, which bypasses RLS, so it cannot tell
 * who is calling unless we say -- and it returns 403 for a farm the token does
 * not own. Moved here from Dashboard.jsx unchanged; every page needs it now.
 */
export const authHeader = async () => {
  const { data } = await supabase.auth.getSession()
  return { Authorization: 'Bearer ' + data.session?.access_token }
}

/** GET a JSON route, turning a non-2xx into a thrown Error carrying `detail`.
 *
 * "Failed to fetch" is the browser's blanket TypeError for a network-level
 * failure (connection refused, CORS, mixed content). It carries no status code
 * and tells the user nothing, so it is renamed here once rather than in every
 * caller.
 */
export async function getJSON(path, { timeoutMs = 150_000 } = {}) {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    throw new Error('You are offline. Check your internet connection and try again.')
  }
  let r
  try {
    r = await fetch(API + path, {
      headers: await authHeader(),
      // The service gives up on a slow Earth Engine first and says why; this
      // only catches a request that never answers at all (dropped network).
      signal: AbortSignal.timeout(timeoutMs),
    })
  } catch (e) {
    if (e.name === 'TimeoutError' || e.name === 'AbortError') {
      throw new Error('This is taking too long. Check your internet connection and ' +
                      'try again in a few minutes.')
    }
    if (e.message === 'Failed to fetch') {
      throw new Error(
        `Cannot reach the prediction service at ${API}. Check your internet connection, ` +
        `or that the service is running (cd ml-service && uvicorn app.main:app --reload).`
      )
    }
    throw e
  }
  return readBody(r)
}

/** FastAPI's `detail` as one readable line. A 422 carries an ARRAY of
 *  {loc, msg} objects, which new Error() would print as "[object Object]". */
export function detailText(detail) {
  if (!detail) return null
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail.map((d) => {
      const where = (d.loc ?? []).filter((p) => p !== 'body').join('.')
      return where ? `${where}: ${d.msg}` : d.msg
    }).join('; ')
  }
  return JSON.stringify(detail)
}

/** The JSON body of a response, or a thrown Error a person can read.
 *
 * Parsed from text, not r.json(): a proxy error page or a crashed worker
 * returns HTML, and r.json() would throw a SyntaxError that says nothing
 * about the service being down. */
export async function readBody(r) {
  const text = await r.text()
  let body = null
  try { body = text ? JSON.parse(text) : null } catch { /* not JSON */ }
  if (!r.ok) {
    throw new Error(detailText(body?.detail) ?? (r.status >= 500
      ? `The prediction service is unavailable (HTTP ${r.status}). Try again in a minute.`
      : `The request failed (HTTP ${r.status}).`))
  }
  if (body === null) throw new Error('The prediction service returned an unreadable response.')
  return body
}
