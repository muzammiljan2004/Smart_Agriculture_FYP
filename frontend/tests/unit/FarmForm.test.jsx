import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

// Leaflet and geoman need a real layout engine; the picker is replaced by a
// stub so the form's own logic is what is under test.
vi.mock('../../src/components/LocationPicker', () => ({ default: () => <div data-testid="map" /> }))
vi.mock('../../src/components/BoundaryEditor', () => ({
  useBoundaryState: () => ({ boundary: null }),
  BoundaryEditorMap: () => null, BoundaryStatus: () => null,
}))

const insert = vi.fn()
vi.mock('../../src/supabase', () => ({
  supabase: {
    from: () => ({ insert: (row) => { insert(row); return { select: () => ({ single: () => pending }) } } }),
    rpc: vi.fn(),
  },
}))
let pending
let resolveInsert

const { default: FarmForm } = await import('../../src/FarmForm.jsx')

beforeEach(() => {
  insert.mockClear()
  pending = new Promise((r) => { resolveInsert = r })
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(JSON.stringify({ trained_crops: ['wheat', 'rice'] })))
})

const nameInput = () => screen.getByPlaceholderText(/Muhammad Aslam/)
const submitBtn = () => screen.getByRole('button', { name: /Register farm/ })

describe('FarmForm', () => {
  it('requires a farmer name and caps it at 120 characters', () => {
    render(<FarmForm onCreated={() => {}} />)
    expect(nameInput()).toBeRequired()
    expect(nameInput()).toHaveAttribute('maxLength', '120')
  })

  it('does not insert when the name is empty (native validation blocks submit)', async () => {
    render(<FarmForm onCreated={() => {}} />)
    await userEvent.click(submitBtn())
    expect(insert).not.toHaveBeenCalled()
  })

  it('sends a script tag as plain data and never renders it as HTML', async () => {
    const { container } = render(<FarmForm onCreated={() => {}} />)
    await userEvent.type(nameInput(), '<script>alert(1)</script>')
    fireEvent.submit(nameInput().closest('form'))
    await waitFor(() => expect(insert).toHaveBeenCalledTimes(1))
    expect(insert.mock.calls[0][0].farmer_name).toBe('<script>alert(1)</script>')
    resolveInsert({ data: null, error: { message: '<img src=x onerror=alert(1)>' } })
    await screen.findByRole('alert')
    expect(container.querySelector('script, img')).toBeNull()
  })

  it('double-click submit sends one request and shows a loading state', async () => {
    render(<FarmForm onCreated={() => {}} />)
    await userEvent.type(nameInput(), 'Aslam')
    await userEvent.dblClick(submitBtn())
    expect(screen.getByRole('button', { name: /Saving/ })).toBeDisabled()
    resolveInsert({ data: { id: 'f1' }, error: null })
    await waitFor(() => expect(insert).toHaveBeenCalledTimes(1))
  })

  it('pressing Enter twice while saving inserts once', async () => {
    render(<FarmForm onCreated={() => {}} />)
    await userEvent.type(nameInput(), 'Aslam')
    await userEvent.type(nameInput(), '{Enter}{Enter}')
    resolveInsert({ data: { id: 'f1' }, error: null })
    await new Promise((r) => setTimeout(r, 50))
    expect(insert).toHaveBeenCalledTimes(1)
  })

  it('sends numeric coordinates inside Punjab and nulls for blank optionals', async () => {
    render(<FarmForm onCreated={() => {}} />)
    await userEvent.type(nameInput(), 'Aslam')
    fireEvent.submit(nameInput().closest('form'))
    await waitFor(() => expect(insert).toHaveBeenCalled())
    const row = insert.mock.calls[0][0]
    const { inPunjab } = await import('../../src/lib/fieldloc.js')
    expect(inPunjab(row.gps_lat, row.gps_lng)).toBe(true)
    expect(row.area_hectares).toBeNull()
    expect(row.planting_date).toBeNull()
    expect(row).not.toHaveProperty('owner_id')
  })

  it('shows a readable database error', async () => {
    render(<FarmForm onCreated={() => {}} />)
    await userEvent.type(nameInput(), 'Aslam')
    fireEvent.submit(nameInput().closest('form'))
    resolveInsert({ data: null, error: { code: '23514', message: 'violates check constraint "farms_district_check"' } })
    expect(await screen.findByRole('alert')).not.toHaveTextContent('23514')
  })
})
