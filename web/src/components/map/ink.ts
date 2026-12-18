/**
 * The width at which a border drawn once looks as it did when both neighbours stroked it.
 *
 * Before ADR-0041 each area stroked its own outline, so a shared border was two translucent
 * strokes, one over the other; one stroke of the same width read as a fainter line. Leaflet
 * put those strokes on a pixel boundary, so a stroke of width `w` covered half of it in each of
 * two pixels, and two of them left `1 - (1 - w/2)^2` in each. This is the single stroke with
 * the same cover. A coast had one stroke, and keeps its width.
 */
export function sharedWeight(weight: number, opacity = 1): number {
  const once = Math.min(1, (weight * opacity) / 2);
  return (2 * (1 - (1 - once) ** 2)) / opacity;
}
