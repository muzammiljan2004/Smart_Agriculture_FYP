import { useEffect, useState } from 'react'
import { GeoJSON, ImageOverlay, MapContainer, TileLayer, useMap } from 'react-leaflet'
import L from 'leaflet'
import { supabase } from '../supabase'
import { getJSON } from '../lib/api'
import { dbError } from '../lib/dbError'
import { haToAcres, validateBoundary } from '../lib/boundary'
import { BoundaryEditorMap, BoundaryStatus, SATELLITE, useBoundaryState } from './BoundaryEditor'
import { Button, Card, CardHead, Modal } from './ui'

function FitTo({ geojson }) {
  const map = useMap()
  useEffect(() => {
    if (geojson) map.fitBounds(L.geoJSON(geojson).getBounds(), { padding: [16, 16], maxZoom: 18 })
  }, [geojson, map])
  return null
}

/** Kept (green) vs excluded (red) pixels inside the drawn boundary.
 *
 * GET /farms/{id}/mask-preview is cached server-side per boundary, so opening
 * this again costs no Earth Engine; the first view of a new outline does, and
 * says so while it waits. It never asks for a prediction.
 */
export function MaskPreview({ farm }) {
  const [state, setState] = useState({ loading: true })
  const key = JSON.stringify(farm.polygon_geojson)

  useEffect(() => {
    let alive = true
    setState({ loading: true })
    getJSON('/farms/' + farm.id + '/mask-preview')
      .then((d) => alive && setState({ data: d }))
      .catch((e) => alive && setState({ error: e.message }))
    return () => { alive = false }
  }, [farm.id, key])

  if (state.loading) {
    return (
      <p className="rounded-xl bg-leaf-50 px-4 py-3 text-sm text-muted ring-1 ring-leaf-100">
        Checking which parts of your field are crop… the first check of a new outline
        takes 10–20 seconds.
      </p>
    )
  }
  if (state.error) {
    return (
      <p role="alert" className="rounded-xl bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-red-100">
        Could not check the field: {state.error}
      </p>
    )
  }
  const d = state.data
  return (
    <div>
      <div className="overflow-hidden rounded-xl ring-1 ring-leaf-100">
        <MapContainer center={[farm.gps_lat, farm.gps_lng]} zoom={16} scrollWheelZoom={false}
                      className="h-64 w-full sm:h-72">
          <TileLayer url={SATELLITE.url} attribution={SATELLITE.attribution} maxZoom={19} />
          <ImageOverlay url={d.png} bounds={d.bounds} opacity={0.55} />
          <GeoJSON data={farm.polygon_geojson}
                   style={{ color: '#d9a441', weight: 2, fillOpacity: 0 }} />
          <FitTo geojson={farm.polygon_geojson} />
        </MapContainer>
      </div>
      <p className="mt-3 text-sm">
        <strong className="font-semibold">
          {Math.round((d.valid_pixel_fraction ?? 0) * 100)}% of your field used
        </strong>{' '}
        <span className="text-muted">
          ({(d.effective_area_ha ?? 0).toFixed(2)} of {Number(farm.area_ha).toFixed(2)} ha)
        </span>
      </p>
      <p className="mt-1 text-xs text-muted">
        <span className="mr-2 inline-block h-2.5 w-2.5 rounded-sm bg-[#2f9e44] align-middle" />used
        <span className="ml-4 mr-2 inline-block h-2.5 w-2.5 rounded-sm bg-[#d94141] align-middle" />excluded.
        Roads, buildings, trees, water, field edges and ground that never turned green this
        season are left out automatically, so the readings describe your crop only.
        {d.edge_fallback && ' This field is too narrow to drop its edges, so they are included.'}
      </p>
    </div>
  )
}

/** Field boundary status, the draw/edit modal, and the mask preview. */
export default function FieldBoundaryCard({ farm, onSaved }) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const edit = useBoundaryState(farm.polygon_geojson ?? null)
  const drawn = Boolean(farm.polygon_geojson)

  function start() {
    edit.reset(farm.polygon_geojson ?? null)
    setErr(null)
    setOpen(true)
  }

  async function save(boundary) {
    setBusy(true)
    setErr(null)
    const { error } = await supabase.rpc('set_farm_boundary',
      { p_farm_id: farm.id, p_boundary: boundary })
    setBusy(false)
    if (error) return setErr(dbError(error, 'The boundary could not be saved.'))
    setOpen(false)
    await onSaved?.()
  }

  async function remove() {
    if (!window.confirm('Remove the drawn boundary? Imagery will be read from a circle '
      + 'around the pin again, as before.')) return
    await save(null)
  }

  const v = edit.boundary ? validateBoundary(edit.boundary) : null

  return (
    <Card>
      <CardHead title="Field boundary"
                right={drawn
                  ? <span className="tnum text-xs text-muted">
                      {Number(farm.area_ha).toFixed(2)} ha · {haToAcres(Number(farm.area_ha)).toFixed(2)} ac
                    </span>
                  : null} />
      <div className="mt-3 space-y-3">
        {drawn ? <MaskPreview farm={farm} /> : (
          <p className="text-sm text-muted">
            No boundary drawn. Imagery is read from a circle around your pin, sized from the
            area you entered — which also picks up roads and neighbouring land. Drawing the
            field makes the readings describe your crop only.
          </p>
        )}
        {err && !open && (
          <p role="alert" className="rounded-xl bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-red-100">{err}</p>
        )}
        <div className="flex flex-wrap gap-2">
          <Button onClick={start}>{drawn ? 'Edit boundary' : 'Draw field boundary'}</Button>
          {drawn && <Button variant="ghost" onClick={remove} disabled={busy}>Remove boundary</Button>}
        </div>
        {drawn && (
          <p className="text-xs text-muted">
            After changing the boundary, fetch satellite imagery again — readings from the old
            outline are not reused for the new one.
          </p>
        )}
      </div>

      <Modal open={open} onClose={() => !busy && setOpen(false)} wide
             title={drawn ? 'Edit field boundary' : 'Draw field boundary'}
             sub="Trace the edge of the field on the satellite image. Drag corners to adjust.">
        <BoundaryEditorMap center={[farm.gps_lat, farm.gps_lng]} value={edit.boundary}
                           onChange={edit.set} />
        <BoundaryStatus boundary={edit.boundary} canUndo={edit.canUndo}
                        onUndo={edit.undo} onClear={edit.clear} />
        {err && (
          <p role="alert" className="mt-3 rounded-xl bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-red-100">{err}</p>
        )}
        <div className="mt-5 flex justify-end gap-2">
          <Button variant="ghost" onClick={() => setOpen(false)} disabled={busy}>Cancel</Button>
          <Button onClick={() => save(edit.boundary)}
                  disabled={busy || !edit.boundary || !v?.ok}>
            {busy ? 'Saving…' : 'Save boundary'}
          </Button>
        </div>
      </Modal>
    </Card>
  )
}
