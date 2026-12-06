import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../../src/supabase', () => ({
  supabase: { auth: { getSession: async () => ({ data: { session: { access_token: 'tok' } } }) } },
}))

const { getJSON, authHeader } = await import('../../src/lib/api.js')

const respond = (status, body, type = 'application/json') =>
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(typeof body === 'string' ? body : JSON.stringify(body),
      { status, headers: { 'Content-Type': type } }))

describe('api.js', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('sends the bearer token', async () => {
    expect(await authHeader()).toEqual({ Authorization: 'Bearer tok' })
  })

  it('returns the JSON body on 2xx', async () => {
    respond(200, { ok: 1 })
    await expect(getJSON('/x')).resolves.toEqual({ ok: 1 })
    expect(fetch).toHaveBeenCalledWith('http://api.test/x',
      { headers: { Authorization: 'Bearer tok' } })
  })

  it('throws FastAPI string detail as the message', async () => {
    respond(404, { detail: 'no farm 123' })
    await expect(getJSON('/x')).rejects.toThrow('no farm 123')
  })

  it('renames the browser network failure into something actionable', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'))
    await expect(getJSON('/x')).rejects.toThrow(/Cannot reach the prediction service/)
  })

  // audit finding 15: r.json() runs before the status check, so a non-JSON
  // 5xx (proxy error page, uvicorn crash) throws a SyntaxError instead of a
  // readable message. it.fails = strict expected failure: flips to an error
  // the day the defect is fixed.
  it.fails('non-JSON 5xx becomes a readable error (finding 15)', async () => {
    respond(502, '<html>Bad Gateway</html>', 'text/html')
    await expect(getJSON('/x')).rejects.toThrow(/502|unavailable|server/i)
  })

  // audit finding 15: FastAPI's 422 detail is an array of objects, which
  // becomes "[object Object]" when passed to new Error().
  it.fails('FastAPI 422 detail array is shown as readable text (finding 15)', async () => {
    respond(422, { detail: [{ loc: ['body', 'ndvi'], msg: 'field required', type: 'missing' }] })
    await expect(getJSON('/x')).rejects.toThrow(/ndvi.*field required/)
  })
})
