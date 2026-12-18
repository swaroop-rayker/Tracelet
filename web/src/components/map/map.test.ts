/**
 * The Geography map overflow (ERRORS E109): the map painted over the sticky header, its zoom
 * control sat on the breadcrumb, and it opened (or was wheeled out) onto an empty ocean.
 *
 * Leaflet cannot run without a DOM here (ES5), so the containment is asserted on the
 * stylesheet and the map's options on its source, and the view on the pure `fit` module.
 */

import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { sharedWeight } from './ink';
import { fitBox, fitKey, INDIA, mainBox, type Box } from './fit';

const read = (path: string): string => readFileSync(new URL(path, import.meta.url), 'utf8');

/** The declarations of the first rule whose selector is exactly `selector`. */
function rule(sheet: string, selector: string): string {
  const match = new RegExp(`(^|\\n)${selector.replace(/\./g, '\\.')}\\s*\\{([^}]*)\\}`).exec(sheet);
  if (match?.[2] === undefined) throw new Error(`no ${selector} rule`);
  return match[2];
}

describe('the map stays inside its card (E109)', () => {
  const data = read('../../styles/data.css');

  it('is its own stacking context, so Leaflet z-index 400-1000 cannot pass the header', () => {
    const map = rule(data, '.map');
    expect(map).toMatch(/isolation:\s*isolate/);
    expect(map).toMatch(/position:\s*relative/);
    expect(map).toMatch(/overflow:\s*hidden/);
  });

  it.each(['VisitMap.tsx', 'GeofenceMap.tsx'])('%s hosts Leaflet in a .map container', (f) => {
    expect(read(`./${f}`)).toMatch(/className=\{?[^>]*\bmap\b/);
  });

  it('the canvases above the areas let clicks and hovers through (E112)', () => {
    // A canvas takes every pointer event over its whole extent: without this, no country could
    // be opened and no state picked. Every pane drawn over the areas must be listed.
    const free = /((?:\.map \.leaflet-[\w-]+-pane canvas,?\s*)+)\{\s*pointer-events:\s*none;/.exec(
      data,
    );
    const listed = [...(free?.[1] ?? '').matchAll(/\.leaflet-([\w-]+)-pane/g)].map((m) => m[1]);
    const panes = ['VisitMap.tsx', 'GeofenceMap.tsx'].flatMap((f) =>
      [...read(`./${f}`).matchAll(/const (?:LINES?|HIGHLIGHT)_PANE = '([\w-]+)'/g)].map(
        (m) => m[1],
      ),
    );
    expect(panes).toHaveLength(4);
    expect(listed.sort()).toEqual(panes.sort());
  });

  it('the geofence editor takes the wheel only once it has focus', () => {
    const source = read('./GeofenceMap.tsx');
    expect(source).toMatch(/scrollWheelZoom:\s*false/);
    expect(source).toMatch(/scrollWheelZoom\.enable\(\)/);
    expect(source).toMatch(/scrollWheelZoom\.disable\(\)/);
  });

  it('the wheel scrolls the page until the map has focus, and a resize refits', () => {
    const source = read('./VisitMap.tsx');
    expect(source).toMatch(/scrollWheelZoom:\s*false/);
    expect(source).toMatch(/scrollWheelZoom\.enable\(\)/);
    expect(source).toMatch(/new ResizeObserver\(/);
    expect(source).toMatch(/invalidateSize\(/);
    // The old fixed opening view over the Atlantic and Africa is gone.
    expect(source).not.toMatch(/center:\s*\[20,\s*30\]/);
  });
});

/** A rectangle as a GeoJSON ring, `[lng, lat]`. */
function square(west: number, south: number, east: number, north: number): number[][] {
  return [
    [west, south],
    [east, south],
    [east, north],
    [west, north],
    [west, south],
  ];
}

describe('a border drawn once looks as it did drawn twice (E112)', () => {
  it.each([
    [0.5, 1],
    [0.75, 1],
    [0.5, 0.8],
  ])('width %d at opacity %d', (weight, opacity) => {
    const twice = 1 - (1 - (weight * opacity) / 2) ** 2;
    expect((sharedWeight(weight, opacity) * opacity) / 2).toBeCloseTo(twice);
    expect(sharedWeight(weight, opacity)).toBeLessThan(2 * weight);
  });
});

describe('where the map opens (E109)', () => {
  it('opens on India when nothing is placed', () => {
    expect(fitBox([], [])).toEqual(INDIA);
  });

  it('fits a country by its largest polygon, not across the antimeridian', () => {
    // The United States, roughly: the lower 48, Alaska, and an Aleutian sliver past 180.
    const usa: GeoJSON.MultiPolygon = {
      type: 'MultiPolygon',
      coordinates: [
        [square(-124.7, 24.5, -66.9, 49.4)],
        [square(-168, 54, -141, 71.4)],
        [square(172.4, 52.3, 179.9, 53.1)],
      ],
    };
    expect(mainBox(usa)).toEqual([
      [24.5, -124.7],
      [49.4, -66.9],
    ]);
  });

  it('ignores holes and non-areas', () => {
    const withHole: GeoJSON.Polygon = {
      type: 'Polygon',
      coordinates: [square(70, 8, 90, 30), square(0, 0, 179, 89)],
    };
    expect(mainBox(withHole)).toEqual([
      [8, 70],
      [30, 90],
    ]);
    expect(mainBox({ type: 'Point', coordinates: [77, 12] })).toBeNull();
    expect(mainBox(null)).toBeNull();
  });

  it('holds every area and every point', () => {
    const karnataka: Box = [
      [11.6, 74],
      [18.5, 78.6],
    ];
    expect(fitBox([karnataka], [[28.6, 77.2]])).toEqual([
      [11.6, 74],
      [28.6, 78.6],
    ]);
  });

  it('refits for a new question, not for a redraw', () => {
    expect(fitKey('admin1', ['IN|Karnataka', 'IN|Delhi'])).toBe(
      fitKey('admin1', ['IN|Delhi', 'IN|Karnataka']),
    );
    expect(fitKey('admin1', ['IN|Delhi'])).not.toBe(fitKey('countries', ['IN|Delhi']));
  });
});
