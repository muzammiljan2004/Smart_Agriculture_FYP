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
    expect(fetch).toHaveBeenCalledWith('http://api.test/x', expect.objectContaining(
      { headers: { Authorization: 'Bearer tok' }, signal: expect.any(AbortSignal) }))
  })

  it('a request that never answers becomes a check-your-connection message', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(
      new DOMException('The operation timed out.', 'TimeoutError'))
    await expect(getJSON('/x')).rejects.toThrow(/check your internet connection/i)
  })

  it('offline is reported before trying', async () => {
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    const f = vi.spyOn(globalThis, 'fetch')
    await expect(getJSON('/x')).rejects.toThrow(/offline/i)
    expect(f).not.toHaveBeenCalled()
  })

  it('throws FastAPI string detail as the message', async () => {
    respond(404, { detail: 'no farm 123' })
    await expect(getJSON('/x')).rejects.toThrow('no farm 123')
  })

  it('renames the browser network failure into something actionable', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'))
    await expect(getJSON('/x')).rejects.toThrow(/Cannot reach the prediction service/)
  })

  // audit finding 15 (fixed): a non-JSON 5xx used to throw a SyntaxError.
  it('non-JSON 5xx becomes a readable error (finding 15)', async () => {
    respond(502, '<html>Bad Gateway</html>', 'text/html')
    await expect(getJSON('/x')).rejects.toThrow(/502|unavailable|server/i)
  })

  // audit finding 15 (fixed): FastAPI's 422 detail array used to print
  // as "[object Object]".
  it('FastAPI 422 detail array is shown as readable text (finding 15)', async () => {
    respond(422, { detail: [{ loc: ['body', 'ndvi'], msg: 'field required', type: 'missing' }] })
    await expect(getJSON('/x')).rejects.toThrow(/ndvi.*field required/)
  })
})
