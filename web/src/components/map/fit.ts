/**
 * Where the visit map opens (DESIGN 6.6, ERRORS E109): on the data, or on India when there is
 * none. Pure and free of Leaflet, so it is tested without a DOM.
 *
 * An area is fitted by its **largest polygon**, not its whole extent: the United States runs
 * from the Aleutians to Maine across the antimeridian and France reaches French Guiana, so a
 * whole-extent fit of either opens on an ocean.
 */

/** `[[south, west], [north, east]]`, as Leaflet's `fitBounds` takes it. */
export type Box = readonly [readonly [number, number], readonly [number, number]];

/** India, the primary audience (CLAUDE.md 1): the view when nothing is placed. */
export const INDIA: Box = [
  [6.5, 68.1],
  [35.7, 97.4],
];

type Ring = readonly (readonly number[])[];

function ringBox(ring: Ring): Box | null {
  let south = Infinity;
  let west = Infinity;
  let north = -Infinity;
  let east = -Infinity;
  for (const [lng, lat] of ring) {
    if (lng === undefined || lat === undefined) continue;
    south = Math.min(south, lat);
    north = Math.max(north, lat);
    west = Math.min(west, lng);
    east = Math.max(east, lng);
  }
  return Number.isFinite(south)
    ? [
        [south, west],
        [north, east],
      ]
    : null;
}

function area(box: Box): number {
  return (box[1][0] - box[0][0]) * (box[1][1] - box[0][1]);
}

/** The box of a geometry's largest polygon (by box area), or null for anything else. */
export function mainBox(geometry: GeoJSON.Geometry | null | undefined): Box | null {
  if (geometry === null || geometry === undefined) return null;
  const outers: Ring[] =
    geometry.type === 'Polygon'
      ? geometry.coordinates.slice(0, 1)
      : geometry.type === 'MultiPolygon'
        ? geometry.coordinates.flatMap((polygon) => polygon.slice(0, 1))
        : [];
  let best: Box | null = null;
  for (const ring of outers) {
    const box = ringBox(ring);
    if (box !== null && (best === null || area(box) > area(best))) best = box;
  }
  return best;
}

/** The smallest box holding every area box and every `[lat, lng]` point; India if empty. */
export function fitBox(areas: readonly Box[], points: readonly (readonly [number, number])[]): Box {
  const all: Box[] = [
    ...areas,
    ...points.map(([lat, lng]): Box => [
      [lat, lng],
      [lat, lng],
    ]),
  ];
  if (all.length === 0) return INDIA;
  return all.reduce<Box>(
    (acc, b) => [
      [Math.min(acc[0][0], b[0][0]), Math.min(acc[0][1], b[0][1])],
      [Math.max(acc[1][0], b[1][0]), Math.max(acc[1][1], b[1][1])],
    ],
    all[0] ?? INDIA,
  );
}

/**
 * What decides the fit: the layer and the set of shaded areas. A new theme, a new cluster
 * size or a redraw keeps the view the person chose; a new layer, period or filter refits.
 */
export function fitKey(layer: string, areaKeys: Iterable<string>): string {
  return `${layer}:${[...areaKeys].sort().join(',')}`;
}
