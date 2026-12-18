// Builds the map boundaries in web/public/geo/<version>/ (ADR-0041, F9.AC5, F6.AC1).
//
//   node scripts/build-boundaries.mjs <sources> [--only=IN,LK] [--no-close] [--reuse-close=<v>]
//
// A full build takes about 35 minutes and 7 GB, nearly all of it the close tier;
// --reuse-close carries that over from an earlier version when only the other tiers change.
//
// <sources> holds the inputs, none of them committed (/.geo-sources/ is ignored). Natural Earth
// is from github.com/nvkelso/natural-earth-vector, tag v5.1.2, geojson/; OpenStreetMap from
// osmdata.openstreetmap.de/data/land-polygons.html:
//   ne_10m_admin_0_countries_ind.geojson     Natural Earth v5.1.2 countries, India point of
//                                            view (owner decision, M5). Public domain.
//   ne_10m_admin_1_states_provinces.geojson  Natural Earth v5.1.2 first-order divisions.
//                                            Public domain. No point-of-view variant exists.
//   cities1000.txt, admin1CodesASCII.txt     GeoNames (CC BY 4.0): the files the inference
//                                            engine itself loads (tracelet geodb status).
//   land-polygons-split-4326.zip, unpacked   OpenStreetMap land polygons (ODbL 1.0), for the
//     as land-polygons-split-4326/           close tier's coastline only.
//
// Output (committed, so a deploy needs no network), under web/public/geo/<version>/:
//   low.json          every country, light, for zoom 1-2
//   world.json        every country, for zoom 3-4
//   c/<CC>.json       one country and its divisions, for zoom 5-7, with its close-tier index
//   z/<CC>/<id>.json  one division (or a country's remainder), for zoom 8-9 in the editor
//   LICENSE.txt       what each file is derived from, and its licence
// each as TopoJSON with a .br (the only one committed) and a .gz beside it, and web/src/components/map/
// boundaries.manifest.json, which the maps import to find them.
//
// **One topology.** Divisions and countries are cut into one flat mosaic, so every coast and
// border is a single shared edge. A country is the pieces its point-of-view polygon covers,
// with its coast taken from its divisions (Natural Earth's country file is a thinned copy of
// the division file's coast); where the two disagree inland -- the disputed areas -- the
// country follows the point of view and the divisions stay as Natural Earth draws them.
//
// **Simplified after the topology**, in Web Mercator, so a tolerance is a number of screen
// pixels at any latitude. Islands under ISLAND_PX at a tier's deepest zoom are left out
// rather than drawn as triangles, unless they are all a feature has.
//
// **Codes and names are frozen** (scripts/boundary-ids.json): the build fails if an ID from
// the M5 files is missing. GeoNames still decides new names, exactly as in M5:
//   1. a Natural Earth polygon's `gn_a1_code`, when GeoNames has it;
//   2. otherwise the admin1 that 60 % or more of the GeoNames places inside it belong to;
//   3. otherwise, with no place inside (a small island), the nearest place's admin1.

import { createHash } from 'node:crypto';
import {
  cpSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliCompressSync, brotliDecompressSync, constants, gzipSync } from 'node:zlib';
import mapshaper from 'mapshaper';
import { OsmLand } from './osm-land.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const source = args.find((a) => !a.startsWith('--'));
if (!source) {
  console.error('usage: node scripts/build-boundaries.mjs <sources> [--only=IN,LK] [--no-close]');
  process.exit(2);
}
const onlyArg = args.find((a) => a.startsWith('--only='))?.slice(7) ?? null;
const ONLY = onlyArg === null ? null : new Set(onlyArg.split(','));
const CLOSE = !args.includes('--no-close');
/** Reuse an earlier build's close tier (its inputs and rules unchanged): `--reuse-close=<v>`. */
const REUSE_CLOSE = args.find((a) => a.startsWith('--reuse-close='))?.slice(14) ?? null;

/** Pinned inputs: a different file is refused (the OSM one is not versioned upstream). */
const PINNED = {
  'ne_10m_admin_0_countries_ind.geojson':
    '3e67a5a6ddeff3247ca8400cd2514fd4a5ac6e5432823b25d610a7028597d45f',
  'ne_10m_admin_1_states_provinces.geojson':
    '22d0e3ad85eb3e27f17cabf8ba2d50e554fbc27a87796ff891d958185da62fb5',
};

/** land_polygons.shp from land-polygons-split-4326.zip, data of 2026-12-15T07:00Z. */
const OSM_LAND = 'b3de0b9c7dd34f136ea566dfc23e2563adfbdf5e035ecfd2526b63a2842beafa';

/** Mercator metres per CSS pixel at a zoom (256 px tiles). */
const PX = (zoom) => 156543.03392804097 / 2 ** zoom;

/** Each tier's deepest zoom; error and islands are judged there (ADR-0041 item 4). */
export const TIERS = {
  // The light tier the editor opens on (its world view starts at zoom 2).
  low: { maxZoom: 2, tolerancePx: 0.6, islandPx: 2 },
  // The world tiers are finer than the others: at 1 px, islands 10-15 px across still looked
  // like cut polygons, and India's border lost a little of the areas it claims.
  world: { maxZoom: 4, tolerancePx: 0.6, islandPx: 2 },
  country: { maxZoom: 7, tolerancePx: 1, islandPx: 2 },
  close: { maxZoom: 9, tolerancePx: 1, islandPx: 1 },
};
const ISLAND_PX = (tier) => (TIERS[tier].islandPx * PX(TIERS[tier].maxZoom)) ** 2;

/** Countries with parts on both sides of 180°: the far-side parts move by 360° (item 5). */
const SHIFT_EAST = new Set(['RU', 'FJ', 'KI', 'NZ']); // parts west of -90° gain 360°
const SHIFT_WEST = new Set(['US']); // parts east of +90° lose 360°

const R = 6378137;
const MAX_LAT = 85.05112878;

function log(...parts) {
  console.log(`[${((Date.now() - started) / 1000).toFixed(1)}s]`, ...parts);
}
const started = Date.now();

function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex');
}

for (const [name, want] of Object.entries(PINNED)) {
  const got = sha256(join(source, name));
  if (got !== want) throw new Error(`${name}: SHA-256 ${got}, expected ${want}`);
}

// ---------------------------------------------------------------------------
// Geometry helpers
// ---------------------------------------------------------------------------

function polygonsOf(geom) {
  if (geom === null) return [];
  return geom.type === 'Polygon' ? [geom.coordinates] : geom.coordinates;
}

function project([lng, lat]) {
  const phi = (Math.max(-MAX_LAT, Math.min(MAX_LAT, lat)) * Math.PI) / 180;
  return [(lng * Math.PI * R) / 180, R * Math.log(Math.tan(Math.PI / 4 + phi / 2))];
}

function unproject([x, y]) {
  return [
    (x / R) * (180 / Math.PI),
    (2 * Math.atan(Math.exp(y / R)) - Math.PI / 2) * (180 / Math.PI),
  ];
}

/** A part's longitude shift for the 180° rule, for a feature of `country`. */
function shiftFor(country, part) {
  if (!SHIFT_EAST.has(country) && !SHIFT_WEST.has(country)) return 0;
  const xs = part[0].map(([x]) => x);
  if (SHIFT_EAST.has(country) && Math.max(...xs) < -90) return 360;
  if (SHIFT_WEST.has(country) && Math.min(...xs) > 90) return -360;
  return 0;
}

/** Shift the far-side parts, then project to Web Mercator. */
function prepared(geom, country) {
  const parts = polygonsOf(geom).map((part) => {
    const dx = shiftFor(country, part);
    return part.map((ring) => ring.map(([x, y]) => project([x + dx, y])));
  });
  return parts.length === 1
    ? { type: 'Polygon', coordinates: parts[0] }
    : { type: 'MultiPolygon', coordinates: parts };
}

function ringArea(ring) {
  let a = 0;
  for (let i = 1; i < ring.length; i += 1) {
    a += ring[i - 1][0] * ring[i][1] - ring[i][0] * ring[i - 1][1];
  }
  return Math.abs(a) / 2;
}

// ---------------------------------------------------------------------------
// GeoNames: names, and places to vote with (unchanged from M5)
// ---------------------------------------------------------------------------

const admin1Names = new Map();
for (const line of readFileSync(join(source, 'admin1CodesASCII.txt'), 'utf8').split('\n')) {
  const fields = line.split('\t');
  // Field 2 is the ASCII name, which is what geonames.py::load_admin1 reads.
  if (fields.length >= 3) admin1Names.set(fields[0], fields[2] || fields[1]);
}

const grid = new Map();
const byCountry = new Map();
for (const line of readFileSync(join(source, 'cities1000.txt'), 'utf8').split('\n')) {
  const f = line.split('\t');
  if (f.length < 11) continue;
  const code = `${f[8]}.${f[10]}`;
  if (!admin1Names.has(code)) continue;
  const place = { lng: Number(f[5]), lat: Number(f[4]), code };
  const key = `${Math.floor(place.lng)},${Math.floor(place.lat)}`;
  if (!grid.has(key)) grid.set(key, []);
  grid.get(key).push(place);
  if (!byCountry.has(f[8])) byCountry.set(f[8], []);
  byCountry.get(f[8]).push(place);
}

function bbox(polygons) {
  let [minX, minY, maxX, maxY] = [Infinity, Infinity, -Infinity, -Infinity];
  for (const p of polygons) {
    for (const [x, y] of p[0]) {
      minX = Math.min(minX, x);
      minY = Math.min(minY, y);
      maxX = Math.max(maxX, x);
      maxY = Math.max(maxY, y);
    }
  }
  return { minX, minY, maxX, maxY };
}

function inRing(x, y, r) {
  let inside = false;
  for (let i = 0, j = r.length - 1; i < r.length; j = i, i += 1) {
    const [xi, yi] = r[i];
    const [xj, yj] = r[j];
    if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}

function inPolygons(x, y, polygons) {
  return polygons.some((p) => inRing(x, y, p[0]) && !p.slice(1).some((hole) => inRing(x, y, hole)));
}

const MAJORITY = 0.6;

function vote(polygons) {
  const b = bbox(polygons);
  const tally = new Map();
  for (let gx = Math.floor(b.minX); gx <= Math.floor(b.maxX); gx += 1) {
    for (let gy = Math.floor(b.minY); gy <= Math.floor(b.maxY); gy += 1) {
      for (const place of grid.get(`${gx},${gy}`) ?? []) {
        if (inPolygons(place.lng, place.lat, polygons)) {
          tally.set(place.code, (tally.get(place.code) ?? 0) + 1);
        }
      }
    }
  }
  let best = null;
  let most = 0;
  let all = 0;
  for (const [code, n] of tally) {
    all += n;
    if (n > most) {
      best = code;
      most = n;
    }
  }
  return best === null ? null : { code: best, share: most / all };
}

function nearest(polygons, country) {
  const b = bbox(polygons);
  const cx = (b.minX + b.maxX) / 2;
  const cy = (b.minY + b.maxY) / 2;
  let best = null;
  let closest = Infinity;
  for (const place of byCountry.get(country) ?? []) {
    const d = (place.lng - cx) ** 2 + (place.lat - cy) ** 2;
    if (d < closest) {
      closest = d;
      best = place.code;
    }
  }
  return best;
}

// ---------------------------------------------------------------------------
// Inputs: countries (point of view) and divisions assigned to GeoNames codes
// ---------------------------------------------------------------------------

const frozen = JSON.parse(readFileSync(join(here, 'boundary-ids.json'), 'utf8'));
const frozenName = new Map(frozen.divisions.map((d) => [d.code, d.name]));

const neCountries = JSON.parse(
  readFileSync(join(source, 'ne_10m_admin_0_countries_ind.geojson'), 'utf8'),
);
const countryFeatures = [];
for (const f of neCountries.features) {
  const p = f.properties;
  // ISO_A2 is -99 for a few countries with an unusual status (France, Norway); the _EH
  // column carries the code anyway. Features with no code at all stay off the map, as in M5.
  const code = p.ISO_A2 !== '-99' ? p.ISO_A2 : p.ISO_A2_EH;
  if (code === '-99') continue;
  if (ONLY && !ONLY.has(code)) continue;
  countryFeatures.push({ code, name: p.NAME, geometry: f.geometry });
}
log(`countries: ${countryFeatures.length}`);

const neStates = JSON.parse(
  readFileSync(join(source, 'ne_10m_admin_1_states_provinces.geojson'), 'utf8'),
);
const stateFeatures = [];
const how = { code: 0, vote: 0, nearest: 0, ambiguous: 0, unassigned: 0 };
for (const f of neStates.features) {
  const p = f.properties;
  if (ONLY && !ONLY.has(p.iso_a2)) continue;
  const full = polygonsOf(f.geometry);
  // A code the M5 files had stays, even where GeoNames has since retired it (Malta's 68 local
  // councils became 6 regions in 2026): IDs are frozen (ADR-0041 item 6).
  let code = admin1Names.has(p.gn_a1_code) || frozenName.has(p.gn_a1_code) ? p.gn_a1_code : null;
  if (code !== null) how.code += 1;
  else {
    const voted = vote(full);
    if (voted !== null && voted.share < MAJORITY) {
      // Spans several GeoNames divisions: still land in the topology, never a division.
      how.ambiguous += 1;
      code = null;
    } else {
      code = voted?.code ?? nearest(full, p.iso_a2);
      if (voted !== null) how.vote += 1;
      else if (code !== null) how.nearest += 1;
      else how.unassigned += 1;
    }
  }
  const country = code === null ? null : code.split('.')[0];
  stateFeatures.push({
    code,
    country,
    name: code === null ? null : (frozenName.get(code) ?? admin1Names.get(code)),
    ne_cc: p.iso_a2,
    geometry: f.geometry,
  });
}
log('divisions assigned', how);

// ---------------------------------------------------------------------------
// One topology: the flat mosaic of divisions and countries
// ---------------------------------------------------------------------------

/** The country feature (by index) that takes a division-only piece of a country. */
const countryIndexByCode = new Map();
for (const [i, c] of countryFeatures.entries()) {
  const prior = countryIndexByCode.get(c.code);
  // Two features can share a code (Australia and its Indian Ocean territories): the larger.
  if (prior === undefined) countryIndexByCode.set(c.code, i);
  else {
    const area = (g) => polygonsOf(g).reduce((s, p) => s + ringArea(p[0]), 0);
    if (area(c.geometry) > area(countryFeatures[prior].geometry)) countryIndexByCode.set(c.code, i);
  }
}
const countriesWithStates = new Set(stateFeatures.map((s) => s.ne_cc));

const statesIn = {
  type: 'FeatureCollection',
  features: stateFeatures.map((s, i) => ({
    type: 'Feature',
    properties: { s_i: i },
    geometry: prepared(s.geometry, s.ne_cc),
  })),
};
const countriesIn = {
  type: 'FeatureCollection',
  features: countryFeatures.map((c, i) => ({
    type: 'Feature',
    properties: { c_i: i },
    geometry: prepared(c.geometry, c.code),
  })),
};

const mosaic = await mapshaper.applyCommands(
  [
    '-i states.json countries.json combine-files',
    '-union target=states,countries fields=s_i,c_i name=pieces',
    '-o pieces.json format=topojson no-quantization target=pieces',
  ].join(' '),
  { 'states.json': statesIn, 'countries.json': countriesIn },
);
const pieces = JSON.parse(mosaic['pieces.json']);
log(`mosaic: ${pieces.objects.pieces.geometries.length} pieces, ${pieces.arcs.length} arcs`);

/** Each piece's arcs, and each arc's pieces. */
function arcIndex(ix) {
  return ix < 0 ? ~ix : ix;
}
function arcsOf(geometry) {
  const out = [];
  const walk = (a) => {
    for (const x of a) {
      if (Array.isArray(x)) walk(x);
      else out.push(arcIndex(x));
    }
  };
  walk(geometry.arcs ?? []);
  return out;
}
const pieceGeoms = pieces.objects.pieces.geometries;
const arcUsers = new Map();
for (const [i, g] of pieceGeoms.entries()) {
  for (const a of arcsOf(g)) {
    if (!arcUsers.has(a)) arcUsers.set(a, new Set());
    arcUsers.get(a).add(i);
  }
}

function pieceArea(g) {
  const ring = (arcs) => {
    const pts = [];
    for (const ix of arcs) {
      const arc = pieces.arcs[arcIndex(ix)];
      const seq = ix < 0 ? [...arc].reverse() : arc;
      pts.push(...seq);
    }
    return ringArea(pts);
  };
  if (g.type === 'Polygon')
    return ring(g.arcs[0]) - g.arcs.slice(1).reduce((s, h) => s + ring(h), 0);
  if (g.type === 'MultiPolygon') {
    return g.arcs.reduce((s, p) => s + ring(p[0]) - p.slice(1).reduce((t, h) => t + ring(h), 0), 0);
  }
  return 0;
}

// Decide every piece: its division (if any) and its country (if any).
const SLIVER = 100e6; // Mercator m²: a point-of-view-only coastal piece above this is kept
const decided = { both: 0, divisionOnly: 0, countryOnlyKept: 0, coastalSliversDropped: 0 };
const decisions = [];
for (const [i, g] of pieceGeoms.entries()) {
  const p = g.properties ?? {};
  const s = p.s_i ?? null;
  const c = p.c_i ?? null;
  let kState = s === null ? null : stateFeatures[s].code;
  let kCountry = c;
  if (s !== null && c !== null) decided.both += 1;
  else if (s !== null) {
    // In a division, outside every country: the division's coast is the one we keep.
    kCountry = countryIndexByCode.get(stateFeatures[s].ne_cc) ?? null;
    decided.divisionOnly += 1;
  } else if (c !== null) {
    const code = countryFeatures[c].code;
    const neighbours = new Set();
    let exterior = false;
    for (const a of arcsOf(g)) {
      const users = arcUsers.get(a);
      if (users.size === 1) exterior = true;
      for (const u of users) {
        if (u === i) continue;
        const q = pieceGeoms[u].properties ?? {};
        const other =
          q.c_i != null
            ? countryFeatures[q.c_i].code
            : q.s_i != null
              ? stateFeatures[q.s_i].ne_cc
              : null;
        neighbours.add(other);
      }
    }
    const onlyOwn = [...neighbours].every((n) => n === code);
    const coastal = exterior && onlyOwn && neighbours.size > 0;
    if (coastal && countriesWithStates.has(code) && pieceArea(g) < SLIVER) {
      // The point-of-view file's thinned coast: the division's coast replaces it.
      kCountry = null;
      decided.coastalSliversDropped += 1;
    } else decided.countryOnlyKept += 1;
    kState = null;
  }
  decisions.push({
    k_state: kState,
    k_country: kCountry,
    keep: kState !== null || kCountry !== null,
    unit: `${kCountry ?? '-'}~${kState ?? '-'}`,
  });
}
// Written only now: deciding a piece reads its neighbours' original properties.
for (const [i, g] of pieceGeoms.entries()) g.properties = decisions[i];
log('pieces decided', decided);
// Serialized once: mapshaper changes an input object in place, so each tier reads text.
const piecesText = JSON.stringify(pieces);

// ---------------------------------------------------------------------------
// Per tier: dissolve, simplify, drop islands, write
// ---------------------------------------------------------------------------

async function tierTopology(tier, scale = 1) {
  const interval = TIERS[tier].tolerancePx * PX(TIERS[tier].maxZoom) * scale;
  const out = await mapshaper.applyCommands(
    [
      '-i pieces.json',
      '-filter "keep === true" target=pieces',
      '-filter "k_country !== null" + name=cp target=pieces',
      '-dissolve2 k_country name=countries target=cp',
      '-filter "k_state !== null" + name=sp target=pieces',
      '-dissolve2 k_state name=states target=sp',
      `-simplify weighted interval=${interval.toFixed(1)} keep-shapes target=countries,states`,
      '-o out.json format=topojson no-quantization target=countries,states',
    ].join(' '),
    { 'pieces.json': piecesText },
  );
  return JSON.parse(out['out.json']);
}

/** Drop island parts smaller than the tier's threshold, unless they are all a feature has. */
function dropIslands(topology, layer, minArea) {
  const geoms = topology.objects[layer].geometries;
  const users = new Map();
  for (const g of geoms) {
    for (const a of arcsOf(g)) users.set(a, (users.get(a) ?? 0) + 1);
  }
  const area = (rings) => {
    const pts = [];
    for (const ix of rings) {
      const arc = topology.arcs[arcIndex(ix)];
      pts.push(...(ix < 0 ? [...arc].reverse() : arc));
    }
    return ringArea(pts);
  };
  const distinct = (rings) => {
    const seen = new Set();
    for (const ix of rings) for (const [x, y] of topology.arcs[arcIndex(ix)]) seen.add(`${x},${y}`);
    return seen.size;
  };
  let dropped = 0;
  for (const g of geoms) {
    const parts = g.type === 'Polygon' ? [g.arcs] : g.type === 'MultiPolygon' ? g.arcs : [];
    const kept = parts.filter((part) => {
      const detached = part.flat().every((ix) => users.get(arcIndex(ix)) === 1);
      // Too small to see, or simplified to a triangle: an island is left out, never a shard.
      return !detached || (area(part[0]) >= minArea && distinct(part[0]) > 3);
    });
    if (kept.length === parts.length) continue;
    // Never a feature's last part: when every part is too small, the largest stays (and if it
    // is a triangle, refineLastTriangles draws it finer).
    const final =
      kept.length > 0
        ? kept
        : [parts.reduce((best, part) => (area(part[0]) > area(best[0]) ? part : best))];
    dropped += parts.length - final.length;
    if (final.length === 1) {
      g.type = 'Polygon';
      g.arcs = final[0];
    } else {
      g.type = 'MultiPolygon';
      g.arcs = final;
    }
  }
  return dropped;
}

/**
 * A feature whose only parts are detached islands simplified to triangles (a small island
 * country) keeps them, drawn from a finer simplification of the same data: the arc is the
 * island's alone, so the country and its division change together.
 */
function refineLastTriangles(topology, fine) {
  const closed = fine.arcs
    .map((arc, i) => ({ arc, i }))
    .filter(
      ({ arc }) =>
        arc.length > 4 &&
        arc[0][0] === arc[arc.length - 1][0] &&
        arc[0][1] === arc[arc.length - 1][1],
    )
    .map(({ arc }) => {
      const xs = arc.map(([x]) => x);
      const ys = arc.map(([, y]) => y);
      return { arc, box: [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)] };
    });
  let refined = 0;
  for (const layer of Object.keys(topology.objects)) {
    const geoms = topology.objects[layer].geometries;
    const users = new Map();
    for (const g of geoms) for (const a of arcsOf(g)) users.set(a, (users.get(a) ?? 0) + 1);
    for (const g of geoms) {
      const parts = g.type === 'Polygon' ? [g.arcs] : g.type === 'MultiPolygon' ? g.arcs : [];
      if (parts.length === 0) continue;
      const shards = parts.filter((part) => {
        if (part.length !== 1 || part[0].length !== 1) return false;
        const a = arcIndex(part[0][0]);
        return (
          users.get(a) === 1 && new Set(topology.arcs[a].map(([x, y]) => `${x},${y}`)).size <= 3
        );
      });
      if (shards.length !== parts.length) continue;
      for (const part of shards) {
        const a = arcIndex(part[0][0]);
        const xs = topology.arcs[a].map(([x]) => x);
        const ys = topology.arcs[a].map(([, y]) => y);
        const [cx, cy] = [
          (Math.min(...xs) + Math.max(...xs)) / 2,
          (Math.min(...ys) + Math.max(...ys)) / 2,
        ];
        const match = closed.find(
          ({ box }) => box[0] <= cx && cx <= box[2] && box[1] <= cy && cy <= box[3],
        );
        if (match === undefined) continue;
        // Same winding as the arc it replaces, so the ring keeps its orientation.
        const signed = (arc) =>
          arc.reduce(
            (t, p, i) => (i === 0 ? 0 : t + arc[i - 1][0] * p[1] - p[0] * arc[i - 1][1]),
            0,
          );
        const coords =
          Math.sign(signed(match.arc)) === Math.sign(signed(topology.arcs[a]))
            ? match.arc
            : [...match.arc].reverse();
        topology.arcs[a] = coords;
        refined += 1;
      }
    }
  }
  return refined;
}

/**
 * A TopoJSON file holding some features of a topology: arcs re-indexed, coordinates back to
 * longitude and latitude, quantized and delta-encoded.
 */
function subset(topology, objects, extra = {}) {
  const used = new Map();
  const remap = (a) => (Array.isArray(a) ? a.map(remap) : remapArc(a));
  const remapArc = (ix) => {
    const k = arcIndex(ix);
    if (!used.has(k)) used.set(k, used.size);
    const n = used.get(k);
    return ix < 0 ? ~n : n;
  };
  const outObjects = {};
  for (const [name, geoms] of Object.entries(objects)) {
    outObjects[name] = {
      type: 'GeometryCollection',
      geometries: geoms
        .filter((g) => g.arcs !== undefined && g.type !== null)
        .map((g) => ({ type: g.type, arcs: remap(g.arcs), properties: g.properties })),
    };
  }
  const arcs = [...used.keys()].map((k) => topology.arcs[k].map(unproject));
  let [x0, y0, x1, y1] = [Infinity, Infinity, -Infinity, -Infinity];
  for (const arc of arcs) {
    for (const [x, y] of arc) {
      x0 = Math.min(x0, x);
      y0 = Math.min(y0, y);
      x1 = Math.max(x1, x);
      y1 = Math.max(y1, y);
    }
  }
  const Q = 1e5;
  const kx = (x1 - x0) / (Q - 1) || 1;
  const ky = (y1 - y0) / (Q - 1) || 1;
  const quantized = arcs.map((arc) => {
    const out = [];
    let px = 0;
    let py = 0;
    let last = null;
    for (const [i, [x, y]] of arc.entries()) {
      const qx = Math.round((x - x0) / kx);
      const qy = Math.round((y - y0) / ky);
      const end = i === arc.length - 1;
      if (last !== null && qx === last[0] && qy === last[1] && !end) continue;
      out.push([qx - px, qy - py]);
      px = qx;
      py = qy;
      last = [qx, qy];
    }
    if (out.length === 1) out.push([0, 0]);
    return out;
  });
  return {
    type: 'Topology',
    bbox: [x0, y0, x1, y1].map((v) => Number(v.toFixed(6))),
    transform: { scale: [kx, ky], translate: [x0, y0] },
    ...extra,
    objects: outObjects,
    arcs: quantized,
  };
}

/** MultiLineString geometries for a set of arcs, grouped by their (class, neighbour) key. */
function lineGeometries(groups) {
  return [...groups.entries()]
    .filter(([, arcs]) => arcs.length > 0)
    .map(([key, arcs]) => {
      const [k, n] = key.split('|');
      return {
        type: 'MultiLineString',
        arcs: arcs.map((a) => [a]),
        properties: n ? { k, n } : { k },
      };
    });
}

const versionHash = createHash('sha256');
versionHash.update(readFileSync(fileURLToPath(import.meta.url)));
for (const name of Object.keys(PINNED)) versionHash.update(PINNED[name]);
versionHash.update(OSM_LAND);
versionHash.update(sha256(join(source, 'admin1CodesASCII.txt')));
const VERSION = versionHash.digest('hex').slice(0, 10);
const geoRoot = join(here, '..', 'public', 'geo');
const out = join(geoRoot, VERSION);
rmSync(out, { recursive: true, force: true });
mkdirSync(join(out, 'c'), { recursive: true });

const sizes = {};
writeFileSync(
  join(out, 'LICENSE.txt'),
  `Map boundaries for Tracelet (ADR-0041)

z/  (close tier) is a Derivative Database of OpenStreetMap, made available under the Open
    Database License 1.0: https://opendatacommons.org/licenses/odbl/1-0/
    Coastline (c) OpenStreetMap contributors, https://www.openstreetmap.org/copyright,
    from osmdata.openstreetmap.de land polygons, data of 2026-12-15. Land and division
    borders: Natural Earth.

low.json, world.json, c/  are made with Natural Earth v5.1.2 (public domain),
    https://www.naturalearthdata.com/

Division names and codes: GeoNames, CC BY 4.0, https://www.geonames.org/
`,
);
function write(rel, body) {
  const text = JSON.stringify(body);
  const buf = Buffer.from(text);
  const path = join(out, rel);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, buf);
  const br = brotliCompressSync(buf, {
    params: {
      [constants.BROTLI_PARAM_QUALITY]: 11,
      [constants.BROTLI_PARAM_SIZE_HINT]: buf.length,
    },
  });
  writeFileSync(`${path}.br`, br);
  writeFileSync(`${path}.gz`, gzipSync(buf, { level: 9 }));
  sizes[rel] = { raw: buf.length, br: br.length };
  return sizes[rel];
}

function countryProps(g) {
  const c = countryFeatures[g.properties.k_country];
  return { code: c.code, name: c.name };
}
function stateProps(g) {
  const s = stateFeatures.find((x) => x.code === g.properties.k_state);
  return { country: s.country, code: s.code, name: s.name };
}

function vertexCount(topology, geoms) {
  const seen = new Set();
  let n = 0;
  for (const g of geoms) {
    for (const a of arcsOf(g)) {
      if (seen.has(a)) continue;
      seen.add(a);
      n += topology.arcs[a].length;
    }
  }
  return n;
}

// --- world (and the light world tier) ------------------------------------
async function worldTier(tier, file) {
  const world = await tierTopology(tier);
  const worldDrops = dropIslands(world, 'countries', ISLAND_PX(tier));
  const worldRefined = refineLastTriangles(world, await tierTopology(tier, 0.25));
  if (worldRefined > 0)
    log(`${file}: ${worldRefined} island countries drawn finer than a triangle`);
  const worldCountries = world.objects.countries.geometries;
  for (const g of worldCountries) g.properties = countryProps(g);
  {
    // Grouped by country (coast) and by pair (border), so a map can leave out the lines of a
    // country it draws from that country's own tier.
    const users = new Map();
    for (const g of worldCountries) {
      for (const a of arcsOf(g)) {
        if (!users.has(a)) users.set(a, new Set());
        users.get(a).add(g.properties.code);
      }
    }
    const groups = new Map();
    for (const [a, codes] of users) {
      const pair = [...codes].sort();
      const key = pair.length === 1 ? `coast|${pair[0]}` : `border|${pair.join('|')}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(a);
    }
    const lines = [...groups.entries()].map(([key, arcs]) => {
      const [k, a, b] = key.split('|');
      return {
        type: 'MultiLineString',
        arcs: arcs.map((x) => [x]),
        properties: k === 'coast' ? { k, c: a } : { k, a, b },
      };
    });
    const size = write(file, subset(world, { countries: worldCountries, lines }));
    log(
      `${file}: ${worldCountries.length} countries, ${vertexCount(world, worldCountries)} vertices, ` +
        `${worldDrops} islands dropped, ${(size.raw / 1024).toFixed(0)} KB raw, ${(size.br / 1024).toFixed(0)} KB br`,
    );
  }
  return worldCountries;
}
await worldTier('low', 'low.json');
const worldCountries = await worldTier('world', 'world.json');

// --- country ---------------------------------------------------------------
const countryTier = await tierTopology('country');
const ctDrops =
  dropIslands(countryTier, 'countries', ISLAND_PX('country')) +
  dropIslands(countryTier, 'states', ISLAND_PX('country'));
{
  const refined = refineLastTriangles(countryTier, await tierTopology('country', 0.25));
  if (refined > 0) log(`country tier: ${refined} islands drawn finer than a triangle`);
}
const ctCountries = countryTier.objects.countries.geometries;
const ctStates = countryTier.objects.states.geometries;
for (const g of ctCountries) g.properties = countryProps(g);
for (const g of ctStates) g.properties = stateProps(g);

const countryUsers = new Map(); // arc -> country codes using it
for (const g of ctCountries) {
  for (const a of arcsOf(g)) {
    if (!countryUsers.has(a)) countryUsers.set(a, []);
    countryUsers.get(a).push(g.properties.code);
  }
}
const stateUsers = new Map(); // arc -> division codes using it
for (const g of ctStates) {
  for (const a of arcsOf(g)) {
    if (!stateUsers.has(a)) stateUsers.set(a, []);
    stateUsers.get(a).push(g.properties.code);
  }
}

// --- close (zoom 8-9, the editor): OpenStreetMap's coast, Natural Earth's borders ---------
//
// Per country: its cells (a cell is one country's part of one division) at full detail, cut
// by OSM land. OSM land beyond Natural Earth's coast goes to the cell it shares the longest
// edge with (`-data-fill`), after it is cut where a border meets the coast, so a coastal strip
// never carries one division's land past the end of its border. Land touching no cell (an
// islet Natural Earth does not have, off its coast) is left out, never assigned by guesswork.

const closeIndex = new Map(); // tier code -> [{ id, bbox, br }]
if (REUSE_CLOSE !== null) {
  const from = join(here, '..', 'public', 'geo', REUSE_CLOSE);
  cpSync(join(from, 'z'), join(out, 'z'), { recursive: true });
  for (const entry of readdirSync(join(from, 'c'))) {
    if (!entry.endsWith('.json.br')) continue;
    const body = JSON.parse(brotliDecompressSync(readFileSync(join(from, 'c', entry))).toString());
    closeIndex.set(entry.slice(0, -8), body.chunks ?? []);
    for (const chunk of body.chunks ?? []) {
      sizes[`z/${entry.slice(0, -8)}/${chunk.id}.json`] = { br: chunk.br };
    }
  }
  log(`close tier reused from ${REUSE_CLOSE}: ${[...closeIndex.values()].flat().length} pieces`);
}
/** A close-tier file's ceiling, compressed; a heavier division is split by whole islands. */
const CHUNK_BR = 300 * 1024;
if (CLOSE && REUSE_CLOSE === null) {
  const landDir = join(source, 'land-polygons-split-4326');
  if (!existsSync(join(landDir, 'land_polygons.shp'))) {
    throw new Error(
      'close tier: unpack land-polygons-split-4326.zip into the sources (or --no-close)',
    );
  }
  // Regenerated daily upstream with no archive: a different download is a deliberate change.
  const osm = sha256(join(landDir, 'land_polygons.shp'));
  if (osm !== OSM_LAND) throw new Error(`land_polygons.shp: SHA-256 ${osm}, expected ${OSM_LAND}`);
  const land = new OsmLand(landDir);
  const fullOut = await mapshaper.applyCommands(
    [
      '-i pieces.json',
      '-filter "keep === true" target=pieces',
      '-dissolve2 unit copy-fields=k_country,k_state name=units target=pieces',
      '-o units.json format=topojson no-quantization target=units',
    ].join(' '),
    { 'pieces.json': piecesText },
  );
  const units = JSON.parse(fullOut['units.json']);
  const unitGeoms = units.objects.units.geometries.filter((g) => g.type !== null);
  const unitInfo = unitGeoms.map((g) => {
    const { k_country: kc, k_state: ks } = g.properties;
    const country = kc === null ? null : countryFeatures[kc].code;
    const stateCountry = ks === null ? null : ks.split('.')[0];
    const owner = country ?? stateCountry;
    const chunk = ks !== null && stateCountry === owner ? ks : owner;
    return { unit: g.properties.unit, owner, chunk, country, state: ks };
  });
  // Every unit as GeoJSON (Mercator), with its box.
  const unitFeatures = unitGeoms.map((g, i) => {
    const polys = (g.type === 'Polygon' ? [g.arcs] : g.arcs).map((poly) =>
      poly.map((ring) => {
        const pts = [];
        for (const ix of ring) {
          const arc = units.arcs[arcIndex(ix)];
          const seq = ix < 0 ? [...arc].reverse() : arc;
          pts.push(...(pts.length > 0 ? seq.slice(1) : seq));
        }
        return pts;
      }),
    );
    let [x0, y0, x1, y1] = [Infinity, Infinity, -Infinity, -Infinity];
    for (const poly of polys) {
      for (const [x, y] of poly[0]) {
        x0 = Math.min(x0, x);
        y0 = Math.min(y0, y);
        x1 = Math.max(x1, x);
        y1 = Math.max(y1, y);
      }
    }
    return {
      box: [x0, y0, x1, y1],
      feature: {
        type: 'Feature',
        properties: unitInfo[i],
        geometry:
          polys.length === 1
            ? { type: 'Polygon', coordinates: polys[0] }
            : { type: 'MultiPolygon', coordinates: polys },
      },
    };
  });

  // Where a border between two cells reaches the coast: the cut that keeps coastal land apart.
  const unitUsers = new Map();
  for (const [i, g] of unitGeoms.entries()) {
    for (const a of arcsOf(g)) {
      if (!unitUsers.has(a)) unitUsers.set(a, []);
      unitUsers.get(a).push(i);
    }
  }
  const coastEnds = new Set();
  for (const [a, users] of unitUsers) {
    if (users.length !== 1) continue;
    const arc = units.arcs[a];
    for (const p of [arc[0], arc[arc.length - 1]]) coastEnds.add(`${p[0]},${p[1]}`);
  }
  const CUT_OUT = 5000; // metres out to sea
  const CUT_IN = 200;
  const cuts = [];
  for (const [a, users] of unitUsers) {
    if (users.length !== 2) continue;
    const arc = units.arcs[a];
    for (const [p, q] of [
      [arc[0], arc[1]],
      [arc[arc.length - 1], arc[arc.length - 2]],
    ]) {
      if (q === undefined || !coastEnds.has(`${p[0]},${p[1]}`)) continue;
      const len = Math.hypot(p[0] - q[0], p[1] - q[1]) || 1;
      const [dx, dy] = [(p[0] - q[0]) / len, (p[1] - q[1]) / len];
      const [nx, ny] = [-dy, dx];
      const from = [p[0] - dx * CUT_IN, p[1] - dy * CUT_IN];
      const to = [p[0] + dx * CUT_OUT, p[1] + dy * CUT_OUT];
      const w = 1; // a 2 m wide cut: invisible at zoom 9 (300 m a pixel)
      cuts.push({
        type: 'Feature',
        properties: {},
        geometry: {
          type: 'Polygon',
          coordinates: [
            [
              [from[0] + nx * w, from[1] + ny * w],
              [to[0] + nx * w, to[1] + ny * w],
              [to[0] - nx * w, to[1] - ny * w],
              [from[0] - nx * w, from[1] - ny * w],
              [from[0] + nx * w, from[1] + ny * w],
            ],
          ],
        },
        box: [
          Math.min(from[0], to[0]),
          Math.min(from[1], to[1]),
          Math.max(from[0], to[0]),
          Math.max(from[1], to[1]),
        ],
      });
    }
  }
  log(`close tier: ${unitFeatures.length} cells, ${cuts.length} border ends at the coast`);

  const meets = (b, r) => b[0] <= r[2] && b[2] >= r[0] && b[1] <= r[3] && b[3] >= r[1];
  const interval = (TIERS.close.tolerancePx * PX(TIERS.close.maxZoom)).toFixed(1);
  const owners = [...new Set(unitInfo.map((u) => u.owner))].filter((o) => o !== 'AQ').sort();
  for (const owner of owners) {
    const mine = unitFeatures.filter((u) => u.feature.properties.owner === owner);
    const box = mine.reduce(
      (b, u) => [
        Math.min(b[0], u.box[0]),
        Math.min(b[1], u.box[1]),
        Math.max(b[2], u.box[2]),
        Math.max(b[3], u.box[3]),
      ],
      [Infinity, Infinity, -Infinity, -Infinity],
    );
    const M = 20000;
    const region = [box[0] - M, box[1] - M, box[2] + M, box[3] + M];
    const near = unitFeatures.filter((u) => meets(u.box, region)).map((u) => u.feature);
    // OSM land for the region, in degrees, a world either side where the region runs past 180°.
    const [lw, ls] = unproject([region[0], region[1]]);
    const [le, ln] = unproject([region[2], region[3]]);
    const polys = [];
    for (const dx of [-360, 0, 360]) {
      const w = Math.max(lw + dx, -180);
      const e = Math.min(le + dx, 180);
      if (w >= e) continue;
      for (const g of land.polygons([w, ls, e, ln])) {
        polys.push({
          type: 'Feature',
          properties: {},
          geometry: {
            type: 'Polygon',
            coordinates: g.coordinates.map((r) => r.map(([x, y]) => project([x - dx, y]))),
          },
        });
      }
    }
    const myCuts = cuts.filter((c) => meets(c.box, region)).map(({ box: _, ...f }) => f);
    const result = await mapshaper.applyCommands(
      [
        '-i units.json land.json cuts.json combine-files',
        `-clip bbox=${region.join(',')} target=units`,
        '-dissolve2 target=land',
        '-clip land target=units + name=inside',
        '-erase units target=land + name=extra0',
        ...(myCuts.length > 0
          ? ['-erase cuts target=extra0 + name=extra']
          : ['-rename-layers extra target=extra0']),
        '-merge-layers target=inside,extra name=cells force',
        '-target cells',
        '-data-fill field=unit',
        '-filter "unit != null && unit !== \'\'" target=cells',
        '-dissolve2 unit target=cells',
        `-simplify weighted interval=${interval} keep-shapes target=cells`,
        '-o cells.json format=topojson no-quantization target=cells',
      ].join(' '),
      {
        'units.json': { type: 'FeatureCollection', features: near },
        'land.json': { type: 'FeatureCollection', features: polys },
        'cuts.json': { type: 'FeatureCollection', features: myCuts },
      },
    );
    const cells = JSON.parse(result['cells.json']);
    const info = new Map(unitInfo.map((u) => [u.unit, u]));
    const geoms = cells.objects.cells.geometries.filter(
      (g) => g.type !== null && info.has(g.properties.unit),
    );
    for (const g of geoms) g.properties = { ...info.get(g.properties.unit) };
    dropIslands(cells, 'cells', ISLAND_PX('close'));
    const users = new Map();
    for (const g of geoms) {
      for (const a of arcsOf(g)) {
        if (!users.has(a)) users.set(a, []);
        users.get(a).push(g.properties);
      }
    }
    const chunks = [];
    const ids = [
      ...new Set(geoms.filter((g) => g.properties.owner === owner).map((g) => g.properties.chunk)),
    ].sort();
    for (const id of ids) {
      const own = geoms.filter((g) => g.properties.owner === owner && g.properties.chunk === id);
      const groups = new Map();
      for (const a of new Set(own.flatMap(arcsOf))) {
        const others = (users.get(a) ?? []).filter((u) => u.chunk !== id);
        const other = others[0];
        const key =
          other === undefined
            ? 'coast'
            : other.owner === owner
              ? `state|${other.chunk}`
              : `border|${other.chunk}`;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(a);
      }
      const areas = own.map((g) => ({
        ...g,
        properties: { c: g.properties.country, s: g.properties.state },
      }));
      const body = subset(cells, { areas, lines: lineGeometries(groups) });
      const size = write(`z/${owner}/${id}.json`, body);
      if (size.br <= CHUNK_BR) {
        chunks.push({ id, bbox: body.bbox, br: size.br });
        continue;
      }
      // Too heavy (an Arctic archipelago): whole islands in groups, west to east, so no piece
      // has an edge that is not a real coast or border. Lines go with the island they bound.
      rmSync(join(out, `z/${owner}/${id}.json`));
      rmSync(join(out, `z/${owner}/${id}.json.br`));
      rmSync(join(out, `z/${owner}/${id}.json.gz`));
      const parts = own.flatMap((g) =>
        (g.type === 'Polygon' ? [g.arcs] : g.arcs).map((arcs) => {
          const xs = arcs[0].flatMap((ix) => cells.arcs[arcIndex(ix)].map(([x]) => x));
          const vertices = arcs.flat().reduce((n, ix) => n + cells.arcs[arcIndex(ix)].length, 0);
          return {
            arcs,
            props: g.properties,
            x: (Math.min(...xs) + Math.max(...xs)) / 2,
            vertices,
          };
        }),
      );
      parts.sort((a, b) => a.x - b.x);
      const pieces = Math.ceil(size.br / (CHUNK_BR * 0.5));
      const per = parts.reduce((n, q) => n + q.vertices, 0) / pieces;
      const bins = [[]];
      let filled = 0;
      for (const part of parts) {
        if (filled >= per && bins.length < pieces) {
          bins.push([]);
          filled = 0;
        }
        bins[bins.length - 1].push(part);
        filled += part.vertices;
      }
      for (const [k, bin] of bins.entries()) {
        const subId = `${id}~${String(k)}`;
        const binAreas = bin.map((q) => ({
          type: 'Polygon',
          arcs: q.arcs,
          properties: { c: q.props.country, s: q.props.state },
        }));
        const binGroups = new Map();
        for (const [key, arcs] of groups) {
          const mine = new Set(bin.flatMap((q) => q.arcs.flat().map(arcIndex)));
          const kept = arcs.filter((a) => mine.has(a));
          if (kept.length > 0) binGroups.set(key, kept);
        }
        const binBody = subset(cells, { areas: binAreas, lines: lineGeometries(binGroups) });
        const binSize = write(`z/${owner}/${subId}.json`, binBody);
        chunks.push({ id: subId, bbox: binBody.bbox, br: binSize.br });
      }
    }
    closeIndex.set(owner, chunks);
    log(
      `close ${owner}: ${chunks.length} pieces, ${(chunks.reduce((t, c) => t + c.br, 0) / 1024).toFixed(0)} KB br`,
    );
  }
  land.close();
}

const manifestCountries = {};
const codes = new Set([
  ...ctCountries.map((g) => g.properties.code),
  ...ctStates.map((g) => g.properties.country),
]);
for (const code of [...codes].sort()) {
  const own = ctCountries.filter((g) => g.properties.code === code);
  const states = ctStates
    .filter((g) => g.properties.country === code)
    .sort((a, b) => a.properties.name.localeCompare(b.properties.name));
  const arcs = new Set([...own.flatMap(arcsOf), ...states.flatMap(arcsOf)]);
  const groups = new Map();
  const add = (key, a) => {
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(a);
  };
  for (const a of arcs) {
    const cu = countryUsers.get(a) ?? [];
    if (cu.includes(code)) {
      const other = cu.find((x) => x !== code);
      if (cu.length === 1) add('coast', a);
      else add(`border|${other ?? code}`, a);
    } else {
      // A division edge inside the country, or beyond its point-of-view border.
      add('state', a);
    }
  }
  const body = subset(
    countryTier,
    { country: own, states, lines: lineGeometries(groups) },
    { chunks: closeIndex.get(code) ?? [] },
  );
  const size = write(`c/${code}.json`, body);
  manifestCountries[code] = {
    bbox: body.bbox,
    states: states.length,
    br: size.br,
  };
}
log(
  `country tier: ${codes.size} files, ${ctDrops} islands dropped, ` +
    `${(Object.values(manifestCountries).reduce((s, c) => s + c.br, 0) / 1024).toFixed(0)} KB br in all`,
);

// --- IDs: nothing from M5 may be missing ------------------------------------
{
  const missing = [];
  const outCodes = new Map();
  // Present means drawn: a feature whose geometry came out empty does not count.
  const drawn = (g) => g.type !== null && g.arcs !== undefined && arcsOf(g).length > 0;
  for (const g of worldCountries.filter(drawn)) {
    outCodes.set(g.properties.code, (outCodes.get(g.properties.code) ?? 0) + 1);
  }
  for (const c of frozen.countries) {
    if (ONLY && !ONLY.has(c.code)) continue;
    if ((outCodes.get(c.code) ?? 0) < c.features) missing.push(`country ${c.code}`);
  }
  const outDivisions = new Map(
    ctStates.filter(drawn).map((g) => [g.properties.code, g.properties]),
  );
  for (const d of frozen.divisions) {
    if (ONLY && !ONLY.has(d.country)) continue;
    const got = outDivisions.get(d.code);
    if (got === undefined) missing.push(`division ${d.code}`);
    else if (got.name !== d.name || got.country !== d.country) missing.push(`renamed ${d.code}`);
  }
  if (missing.length > 0) {
    throw new Error(`IDs missing from the new boundaries (ADR-0041): ${missing.join(', ')}`);
  }
  log('every M5 ID is present');
}

// --- manifest; older versions removed ----------------------------------------
const manifest = {
  version: VERSION,
  tiers: Object.fromEntries(Object.entries(TIERS).map(([k, v]) => [k, { maxZoom: v.maxZoom }])),
  low: { br: sizes['low.json'].br },
  world: { br: sizes['world.json'].br },
  countries: manifestCountries,
};
if (!ONLY) {
  for (const entry of readdirSync(geoRoot)) {
    if (entry !== VERSION) rmSync(join(geoRoot, entry), { recursive: true, force: true });
  }
  writeFileSync(
    join(here, '..', 'src', 'components', 'map', 'boundaries.manifest.json'),
    `${JSON.stringify(manifest, null, 1)}\n`,
  );
}
log(`done: ${VERSION}${CLOSE ? '' : ' (no close tier)'}`);
