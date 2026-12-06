import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { Caveats, CropCheck, PredictionGate, SuitabilityPanel } from '../../src/components/panels.jsx'

// The API's own 404 text (main.py), which is what PredictionGate keys on.
const NO_IMAGERY = 'No satellite imagery has been fetched for this farm yet. Fetch it with: ' +
  'GET /farms/x/timeseries?refresh=true (about 3-7s), then retry this prediction.'

describe('loading, empty and error states', () => {
  it('CropCheck: loading', () => {
    render(<CropCheck check={null} crop="wheat" />)
    expect(screen.getByText(/Comparing a year of satellite images/)).toBeInTheDocument()
  })

  it('CropCheck: error', () => {
    render(<CropCheck error="Earth Engine unavailable" crop="wheat" />)
    expect(screen.getByText(/Could not run the check: Earth Engine unavailable/)).toBeInTheDocument()
  })

  it('CropCheck: mismatch is a warning with the fix', () => {
    render(<CropCheck crop="wheat" check={{ status: 'mismatch', observations: 30,
      headline: "This doesn't look like wheat.", reasons: ['No canopy in Feb.'], notes: [] }} />)
    expect(screen.getByText("Doesn’t match")).toBeInTheDocument()
    expect(screen.getByText(/correct it on the farm/)).toBeInTheDocument()
  })

  it('CropCheck: injected text in a reason renders as text', () => {
    const { container } = render(<CropCheck crop="wheat" check={{ status: 'match',
      observations: 1, headline: '<b>x</b>', reasons: ['<img src=x onerror=alert(1)>'], notes: [] }} />)
    expect(container.querySelector('img, b')).toBeNull()
  })

  it('Caveats: renders nothing when empty', () => {
    const { container } = render(<Caveats items={[]} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('SuitabilityPanel: loading, error, and the not-cropland banner', () => {
    const { rerender } = render(<SuitabilityPanel loading />)
    expect(screen.getByText(/Reading soil and ten years of climate/)).toBeInTheDocument()
    rerender(<SuitabilityPanel error="land data unavailable" />)
    expect(screen.getByText('land data unavailable')).toBeInTheDocument()
    rerender(<SuitabilityPanel data={{ land: {}, results: [], current_crop: 'wheat' }}
      check={{ status: 'not_cropland', headline: 'Not a crop field.' }} />)
    expect(screen.getByText('Not a crop field.')).toBeInTheDocument()
  })

  it('PredictionGate: no imagery offers the fetch button', () => {
    render(<PredictionGate err={NO_IMAGERY}
      crop="wheat" onFetch={() => {}} />)
    expect(screen.getByRole('button', { name: /Fetch satellite imagery/ })).toBeEnabled()
  })

  it('PredictionGate: while fetching the button is disabled', () => {
    render(<PredictionGate err={NO_IMAGERY}
      fetching crop="wheat" onFetch={() => {}} />)
    expect(screen.getByRole('button', { name: /Fetching/ })).toBeDisabled()
  })
})
