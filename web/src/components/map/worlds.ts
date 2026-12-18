/**
 * The world repeats every 360°, but Leaflet draws a shape once, at its own longitude. A map
 * wider than what is left of the world therefore ran out of it (ERRORS E113). These say which
 * repeats of a shape a view shows; the layers draw exactly those.
 */

/**
 * The whole worlds to move a span by, west (negative) or east, so that it meets a view. Any
 * one unit for all five: pixels with the world's width in pixels, or degrees with 360.
 */
export function worldsIn(
  min: number,
  max: number,
  viewMin: number,
  viewMax: number,
  world: number,
): number[] {
  const out: number[] = [];
  for (let k = Math.ceil((viewMin - max) / world); k * world + min <= viewMax; k += 1) {
    out.push(k === 0 ? 0 : k); // never -0
  }
  return out;
}

/** The same meridian, in the repeat nearest to `center`. */
export function nearestLng(lng: number, center: number): number {
  return lng + 360 * Math.round((center - lng) / 360);
}

/**
 * A ring drawn on a repeat of the world, moved back to the real one: the api takes longitudes
 * from -180 to 180 only. Moved whole, by its middle, so it keeps its shape.
 */
export function homeRing(
  ring: readonly (readonly [number, number])[],
): (readonly [number, number])[] {
  const lngs = ring.map(([, lng]) => lng);
  const middle = (Math.min(...lngs) + Math.max(...lngs)) / 2;
  const dx = ring.length === 0 ? 0 : nearestLng(middle, 0) - middle;
  return ring.map(([lat, lng]) => [lat, lng + dx] as const);
}
