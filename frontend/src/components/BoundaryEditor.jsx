import { useCallback, useEffect, useRef, useState } from 'react'
import { LayersControl, MapContainer, TileLayer, useMap } from 'react-leaflet'
import L from 'leaflet'
import '@geoman-io/leaflet-geoman-free'
import '@geoman-io/leaflet-geoman-free/dist/leaflet-geoman.css'
import { haToAcres, validateBoundary } from '../lib/boundary'

/* Drawing a field outline on a Leaflet map.
 *
 * leaflet-geoman-free does the drawing, vertex editing, deleting and touch
 * handling; react-leaflet 4 has no wrapper for it, so BoundaryDraw reaches the
 * map with useMap() and drives map.pm directly. ONE polygon at a time: drawing
 * a new one replaces the old, because a farm has one field boundary.
 *
 * The boundary is GeoJSON throughout ({type: 'Polygon', coordinates: [ring]},
 * [lng, lat]) -- the shape the set_farm_boundary RPC takes and
 * polygon_geojson returns -- so nothing converts it on the way in or out.
 */

const BOUNDARY_STYLE = { color: '#d9a441', weight: 2, fillColor: '#d9a441', fillOpacity: 0.15 }

// Esri World Imagery: free, no API key. Its terms require the attribution
// below and do not cover heavy commercial use without an ArcGIS account --
// fine for this project, worth revisiting before a public launch.
export const SATELLITE = {
  url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
  attribution: 'Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community',
}

/** Undo-able boundary state: {boundary, set, undo, canUndo, clear}. */
export function useBoundaryState(initial = null) {
  // One state object and pure updaters: StrictMode runs updaters twice, and
  // a side effect inside one would push every history entry twice.
  const [st, setSt] = useState({ b: initial, h: [] })
  const set = useCallback((next) => setSt((s) =>
    JSON.stringify(s.b) === JSON.stringify(next) ? s : { b: next, h: [...s.h.slice(-49), s.b] }), [])
  const undo = useCallback(() => setSt((s) =>
    s.h.length ? { b: s.h.at(-1), h: s.h.slice(0, -1) } : s), [])
  const reset = useCallback((value) => setSt({ b: value, h: [] }), [])
  const clear = useCallback(() => set(null), [set])
  return { boundary: st.b, set, undo, canUndo: st.h.length > 0, clear, reset }
}

/** Geoman controls + the one boundary layer. A child of <MapContainer>. */
export function BoundaryDraw({ value, onChange, fit = false }) {
  const map = useMap()
  const layer = useRef(null)
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange

  const emit = useCallback(() => {
    onChangeRef.current(layer.current ? layer.current.toGeoJSON().geometry : null)
  }, [])

  const adopt = useCallback((l) => {
    layer.current = l
    l.setStyle?.(BOUNDARY_STYLE)
    l.on('pm:edit', emit)
  }, [emit])

  useEffect(() => {
    map.pm.addControls({
      position: 'topleft',
      drawPolygon: true, editMode: true, removalMode: true,
      drawMarker: false, drawCircleMarker: false, drawPolyline: false, drawRectangle: false,
      drawCircle: false, drawText: false, cutPolygon: false, rotateMode: false,
      dragMode: false,
    })
    // allowSelfIntersection:false makes geoman refuse to FINISH a crossing
    // outline; the panel below still explains why rather than leaving the
    // farmer clicking a button that does nothing.
    map.pm.setGlobalOptions({ allowSelfIntersection: false, snappable: true,
                              pathOptions: BOUNDARY_STYLE, templineStyle: { color: '#d9a441' } })

    const onCreate = (e) => {
      if (layer.current && layer.current !== e.layer) map.removeLayer(layer.current)
      adopt(e.layer)
      emit()
    }
    const onRemove = (e) => {
      if (e.layer === layer.current) {
        layer.current = null
        emit()
      }
    }
    map.on('pm:create', onCreate)
    map.on('pm:remove', onRemove)
    return () => {
      map.off('pm:create', onCreate)
      map.off('pm:remove', onRemove)
      map.pm.disableDraw()
      map.pm.disableGlobalEditMode()
      map.pm.removeControls()
      if (layer.current) map.removeLayer(layer.current)
      layer.current = null
    }
  }, [map, adopt, emit])

  // Outside changes (an existing farm loading, undo) redraw the layer. A
  // change that came FROM the layer compares equal and is left alone, so an
  // edit in progress is never torn down under the farmer's finger.
  useEffect(() => {
    const current = layer.current ? layer.current.toGeoJSON().geometry : null
    if (JSON.stringify(current) === JSON.stringify(value)) return
    if (layer.current) map.removeLayer(layer.current)
    layer.current = null
    if (value) {
      const l = L.geoJSON(value).getLayers()[0]
      l.addTo(map)
      adopt(l)
      if (fit) map.fitBounds(l.getBounds(), { padding: [24, 24], maxZoom: 18 })
    }
  }, [value, map, adopt, fit])

  return null
}

/** Live area and problems for the current outline, plus undo / clear. */
export function BoundaryStatus({ boundary, canUndo, onUndo, onClear }) {
  const v = boundary ? validateBoundary(boundary) : null
  return (
    <div className="mt-3 space-y-2 text-xs" aria-live="polite">
      <div className="flex flex-wrap items-center gap-2">
        {v?.areaHa != null ? (
          <span className="tnum rounded-full bg-leaf-50 px-3 py-1 font-medium text-leaf-800 ring-1 ring-leaf-100">
            {v.areaHa.toFixed(2)} ha · {haToAcres(v.areaHa).toFixed(2)} acres · {v.vertices} corners
          </span>
        ) : (
          <span className="text-muted">
            Tap the pentagon tool, then tap each corner of your field. Tap the first corner
            again to finish.
          </span>
        )}
        <span className="flex-1" />
        <button type="button" onClick={onUndo} disabled={!canUndo}
                className="rounded-lg border border-leaf-200 px-3 py-1.5 font-medium text-leaf-800
                           hover:bg-leaf-50 disabled:opacity-40">
          Undo
        </button>
        <button type="button" onClick={onClear} disabled={!boundary}
                className="rounded-lg border border-leaf-200 px-3 py-1.5 font-medium text-leaf-800
                           hover:bg-leaf-50 disabled:opacity-40">
          Delete outline
        </button>
      </div>
      {v && v.errors.map((e) => (
        <p key={e} role="alert"
           className="rounded-xl bg-red-50 px-3 py-2 text-red-700 ring-1 ring-red-100">{e}</p>
      ))}
    </div>
  )
}

/** A standalone map for drawing or editing an existing farm's boundary. */
export function BoundaryEditorMap({ center, value, onChange, height = 'h-[22rem] sm:h-[28rem]' }) {
  return (
    <div className="overflow-hidden rounded-xl ring-1 ring-leaf-100">
      <MapContainer center={center} zoom={16} scrollWheelZoom tap
                    className={`${height} w-full`}>
        <LayersControl position="topright">
          <LayersControl.BaseLayer checked name="Satellite">
            <TileLayer url={SATELLITE.url} attribution={SATELLITE.attribution} maxZoom={19} />
          </LayersControl.BaseLayer>
          <LayersControl.BaseLayer name="Street">
            <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
                       attribution="&copy; OpenStreetMap contributors" />
          </LayersControl.BaseLayer>
        </LayersControl>
        <BoundaryDraw value={value} onChange={onChange} fit />
      </MapContainer>
    </div>
  )
}
