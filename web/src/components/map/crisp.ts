/**
 * Boundary layers for the maps (ADR-0041 item 8).
 *
 * Leaflet projects every vertex to a whole CSS pixel; on a 2x screen an outline then steps two
 * device pixels at a time, which reads as a wobble along a coast. These polygons and lines keep
 * the fractional position, which SVG draws crisply at any pixel ratio. Joins and caps are
 * round (Leaflet's default, stated here so it stays so).
 */

import L from 'leaflet';

type Nested = L.LatLng[] | Nested[];

function project(
  map: L.Map,
  latlngs: Nested,
  result: L.Point[][],
  projectedBounds: L.Bounds,
): void {
  if (latlngs[0] instanceof L.LatLng) {
    const origin = map.getPixelOrigin();
    const ring = (latlngs as L.LatLng[]).map((ll) => {
      // One Point per vertex, moved in place (Leaflet's own path allocates once too).
      const p = map.project(ll);
      p.x -= origin.x;
      p.y -= origin.y;
      projectedBounds.extend(p);
      return p;
    });
    result.push(ring);
    return;
  }
  for (const part of latlngs as Nested[]) project(map, part, result, projectedBounds);
}

class CrispPolygon extends L.Polygon {
  // Replaces Leaflet's Polyline#_projectLatlngs, which rounds to whole pixels.
  _projectLatlngs(latlngs: Nested, result: L.Point[][], projectedBounds: L.Bounds): void {
    project(this._map, latlngs, result, projectedBounds);
  }
}

class CrispPolyline extends L.Polyline {
  _projectLatlngs(latlngs: Nested, result: L.Point[][], projectedBounds: L.Bounds): void {
    project(this._map, latlngs, result, projectedBounds);
  }
}

const SHARED: L.PolylineOptions = {
  lineJoin: 'round',
  lineCap: 'round',
};

const renderers = new WeakMap<L.Map, Map<string, L.Canvas>>();

/**
 * One canvas per pane for the boundaries (ADR-0041). A tier is thousands of vertices drawn
 * twice (fills, then lines); as SVG that was a long path string and a DOM node per feature,
 * and first render took 2.4 s on a throttled CPU. Leaflet's canvas renderer draws the same
 * paths into one bitmap, scaled for the screen's pixel ratio, and still answers hover and
 * click per feature. Drawn shapes (Geoman) stay SVG.
 */
export function canvasFor(map: L.Map, pane: string): L.Canvas {
  let byPane = renderers.get(map);
  if (byPane === undefined) {
    byPane = new Map();
    renderers.set(map, byPane);
  }
  let renderer = byPane.get(pane);
  if (renderer === undefined) {
    // Leaflet's default margin: a canvas twice the view's size was four times the raster work
    // on every zoom, on the main thread (SVG rasterises off it).
    renderer = L.canvas({ pane, padding: 0.1 });
    byPane.set(pane, renderer);
  }
  return renderer;
}

const ring = (positions: GeoJSON.Position[]): L.LatLng[] =>
  positions.map(([lng = 0, lat = 0]) => L.latLng(lat, lng));

/** A polygon or multipolygon feature as one layer. */
export function areaLayer(
  geometry: GeoJSON.Polygon | GeoJSON.MultiPolygon,
  options: L.PolylineOptions,
): L.Polygon {
  const latlngs =
    geometry.type === 'Polygon'
      ? geometry.coordinates.map(ring)
      : geometry.coordinates.map((part) => part.map(ring));
  return new CrispPolygon(latlngs, { ...SHARED, ...options });
}

/** A multi-line feature as one layer: one SVG path. */
export function lineLayer(
  geometry: GeoJSON.MultiLineString,
  options: L.PolylineOptions,
): L.Polyline {
  return new CrispPolyline(geometry.coordinates.map(ring), {
    ...SHARED,
    fill: false,
    interactive: false,
    ...options,
  });
}

/** An outline drawn over an area for hover or selection, above the boundary lines. */
export function outlineLayer(
  geometry: GeoJSON.Polygon | GeoJSON.MultiPolygon,
  options: L.PolylineOptions,
): L.Polygon {
  return areaLayer(geometry, { ...options, fill: false, interactive: false });
}
