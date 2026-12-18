/**
 * The boundary tiers (ADR-0041): IDs preserved, the tier rules, and the files' shape and size.
 *
 * The built files are read from web/public/geo through the manifest, the way the maps find
 * them, and decoded with the same TopoJSON client.
 */

import { readFileSync, statSync } from 'node:fs';
import { brotliDecompressSync } from 'node:zlib';
import { feature } from 'topojson-client';
import type { GeometryCollection, Topology } from 'topojson-specification';
import { describe, expect, it } from 'vitest';
import manifest from './boundaries.manifest.json';
import {
  acrossTheSeam,
  chunkDraws,
  chunksIn,
  countriesIn,
  countryDraws,
  worldDraws,
  type CountryTier,
} from './boundaries';

const root = new URL(`../../../public/geo/${manifest.version}/`, import.meta.url);
// Only the Brotli files are committed (ADR-0041); the plain copies may not exist yet.
const read = (path: string): Topology =>
  JSON.parse(
    brotliDecompressSync(readFileSync(new URL(`${path}.br`, root))).toString('utf8'),
  ) as Topology;
const brotli = (path: string): number => statSync(new URL(`${path}.br`, root)).size;

type Props = Record<string, string | null | undefined>;
function features(topology: Topology, name: string): GeoJSON.Feature<GeoJSON.Geometry, Props>[] {
  const object = topology.objects[name] as GeometryCollection | undefined;
  if (object === undefined) return [];
  return (
    feature(topology, object) as unknown as { features: GeoJSON.Feature<GeoJSON.Geometry, Props>[] }
  ).features;
}
const drawn = (f: GeoJSON.Feature<GeoJSON.Geometry | null>): boolean =>
  f.geometry !== null && 'coordinates' in f.geometry && f.geometry.coordinates.length > 0;

interface Frozen {
  readonly countries: readonly { code: string; features: number }[];
  readonly divisions: readonly { country: string; code: string; name: string }[];
}
const frozen = JSON.parse(
  readFileSync(new URL('../../../scripts/boundary-ids.json', import.meta.url), 'utf8'),
) as Frozen;

describe('every ID of the M5 boundary files is still drawn (ADR-0041)', () => {
  const world = features(read('world.json'), 'countries').filter(drawn);

  it('every country code, as many features as before', () => {
    const missing = frozen.countries.filter(
      (c) => world.filter((f) => f.properties.code === c.code).length < c.features,
    );
    expect(missing).toEqual([]);
  });

  it('every division: its country, code and name, with geometry', () => {
    const byCountry = new Map<string, Map<string, Props>>();
    const missing = frozen.divisions.filter((d) => {
      let states = byCountry.get(d.country);
      if (states === undefined) {
        states = new Map(
          features(read(`c/${d.country}.json`), 'states')
            .filter(drawn)
            .map((f) => [String(f.properties.code), f.properties]),
        );
        byCountry.set(d.country, states);
      }
      const got = states.get(d.code);
      return got === undefined || got.name !== d.name || got.country !== d.country;
    });
    expect(missing).toEqual([]);
  });
});

describe('the tier rules', () => {
  it('finds countries in a view, across 180° too', () => {
    expect(countriesIn([73, 8, 78, 14])).toContain('IN');
    // Fiji is stored 174°E-182°E: a view west of the date line finds it, and so does its copy.
    expect(countriesIn([-179.9, -18, -178, -16])).toContain('FJ');
    expect(countriesIn([178, -18, 179.9, -16])).toContain('FJ');
  });

  it('draws a shared border once, and a country shown alone draws all of its own', () => {
    const tiered = new Set(['IN', 'PK']);
    expect(countryDraws('IN', { k: 'border', n: 'PK' }, tiered)).toBe(true);
    expect(countryDraws('PK', { k: 'border', n: 'IN' }, tiered)).toBe(false);
    expect(countryDraws('PK', { k: 'border', n: 'IN' }, tiered, true)).toBe(true);
    expect(countryDraws('PK', { k: 'border', n: 'AF' }, tiered)).toBe(true);
    expect(worldDraws({ k: 'coast', c: 'IN' }, tiered)).toBe(false);
    expect(worldDraws({ k: 'border', a: 'AF', b: 'PK' }, tiered)).toBe(false);
    expect(worldDraws({ k: 'border', a: 'AF', b: 'IR' }, tiered)).toBe(true);
    expect(chunkDraws('IN.19', { k: 'state', n: 'IN.13' }, new Set(['IN.19', 'IN.13']))).toBe(
      false,
    );
    expect(chunkDraws('IN.13', { k: 'state', n: 'IN.19' }, new Set(['IN.19', 'IN.13']))).toBe(true);
    expect(chunkDraws('IN.19', { k: 'border', n: 'PK.01' }, new Set(['IN.19']))).toBe(true);
  });

  it('copies shapes near 180° to the other side, and only those', () => {
    const near: GeoJSON.Feature<GeoJSON.Polygon> = {
      type: 'Feature',
      properties: {},
      geometry: {
        type: 'Polygon',
        coordinates: [
          [
            [178, -17],
            [181, -17],
            [181, -16],
            [178, -17],
          ],
        ],
      },
    };
    const far: GeoJSON.Feature<GeoJSON.Polygon> = {
      type: 'Feature',
      properties: {},
      geometry: {
        type: 'Polygon',
        coordinates: [
          [
            [77, 12],
            [78, 12],
            [78, 13],
            [77, 12],
          ],
        ],
      },
    };
    const copies = acrossTheSeam([near, far]);
    expect(copies).toHaveLength(1);
    expect(copies[0]?.geometry.coordinates[0]?.[0]).toEqual([-182, -17]);
  });

  it('picks the close pieces around a view', () => {
    const tier = {
      chunks: [
        { id: 'IN.19', bbox: [74, 11.5, 78.6, 18.5] },
        { id: 'IN.07', bbox: [76.8, 28.4, 77.4, 28.9] },
      ],
    } as unknown as CountryTier;
    expect(chunksIn(tier, [74.5, 12.5, 75.2, 13.2])).toEqual(['IN.19']);
  });
});

/** A ring's longest side, in CSS pixels at a zoom (Web Mercator, 256 px tiles). */
function ringPx(ring: GeoJSON.Position[], zoom: number): number {
  const scale = (256 * 2 ** zoom) / 360;
  const ys = ring.map(([, lat = 0]) => {
    const phi = (Math.max(-85, Math.min(85, lat)) * Math.PI) / 180;
    return (180 / Math.PI) * Math.log(Math.tan(Math.PI / 4 + phi / 2)) * scale;
  });
  const xs = ring.map(([lng = 0]) => lng * scale);
  return Math.max(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys));
}

/**
 * The detached parts (islands: no edge shared with another feature) whose outer ring has three
 * points or fewer, in pixels at `zoom`. Parts that share an edge cannot be left out without a
 * hole beside them (an exclave such as Vorukh or Oecusse, the Gaza Strip), so only islands are
 * held to "never a triangle".
 */
function islandTriangles(topology: Topology, object: string, zoom: number): number[] {
  const { scale = [1, 1], translate = [0, 0] } = topology.transform ?? {};
  const arcs = topology.arcs.map((arc) => {
    let x = 0;
    let y = 0;
    return arc.map(([dx = 0, dy = 0]) => {
      x += dx;
      y += dy;
      return [x * scale[0] + translate[0], y * scale[1] + translate[1]];
    });
  });
  const geoms = (topology.objects[object] as GeometryCollection).geometries as {
    type: string;
    arcs?: number[][] | number[][][];
  }[];
  const index = (i: number): number => (i < 0 ? ~i : i);
  const uses = new Map<number, number>();
  const partsOf = (g: (typeof geoms)[number]): number[][][] =>
    g.type === 'Polygon'
      ? [g.arcs as number[][]]
      : g.type === 'MultiPolygon'
        ? (g.arcs as number[][][])
        : [];
  for (const g of geoms) {
    for (const part of partsOf(g))
      for (const ring of part)
        for (const a of ring) uses.set(index(a), (uses.get(index(a)) ?? 0) + 1);
  }
  const out: number[] = [];
  for (const g of geoms) {
    for (const part of partsOf(g)) {
      const outer = part[0] ?? [];
      if (!part.flat().every((a) => uses.get(index(a)) === 1)) continue;
      const points = outer.flatMap((a) => arcs[index(a)] ?? []);
      if (new Set(points.map((q) => q.join())).size > 3) continue;
      const px = ringPx(points, zoom);
      if (px >= 3) out.push(Number(px.toFixed(1)));
    }
  }
  return out;
}

describe('the files', () => {
  it.each([
    ['low.json', 'countries', manifest.tiers.low.maxZoom],
    ['world.json', 'countries', manifest.tiers.world.maxZoom],
    ['c/IN.json', 'states', manifest.tiers.country.maxZoom],
    ['c/PH.json', 'country', manifest.tiers.country.maxZoom],
    ['c/ID.json', 'country', manifest.tiers.country.maxZoom],
  ])('%s: no island drawn as a triangle you could see (3 px and over)', (path, object, zoom) => {
    expect(islandTriangles(read(path), object, zoom)).toEqual([]);
  });

  it('the world tier is no heavier than the file it replaced (272 KB as transferred)', () => {
    expect(brotli('world.json')).toBeLessThanOrEqual(272 * 1024);
  });

  it('a country tier is under 300 KB compressed', () => {
    const heavy = Object.entries(manifest.countries)
      .filter(([, c]) => c.br > 300 * 1024)
      .map(([code]) => code);
    expect(heavy).toEqual([]);
  });
});
