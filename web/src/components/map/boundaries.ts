/**
 * Map boundaries in detail tiers (ADR-0041), shared by the visit map and the geofence editor.
 *
 * Every file comes from one topology (scripts/build-boundaries.mjs), so a coast or a border is
 * the same edge in every layer and every tier:
 * - **world** (zoom 1-4): every country, lighter for zoom 1-2 (the editor opens there);
 * - **country** (zoom 5-7): one country and its divisions, loaded when a country is picked or
 *   is in view at zoom 5 and over;
 * - **close** (zoom 8-9, the editor): one division at a time, with OpenStreetMap's coastline.
 *
 * Lines are their own features, a coast or a border once each, so a map fills its areas
 * without a stroke and draws these over them. A tier replaces the one before only once every
 * file it needs has arrived: a map keeps what it has while loading, and if a load fails.
 */

import manifest from './boundaries.manifest.json';
import { decodeTopology, type Decoded } from './decode';

export interface CountryProps {
  readonly code: string;
  readonly name: string;
}

export interface DivisionProps {
  readonly country: string;
  readonly code: string;
  readonly name: string;
}

/**
 * A line: `coast` (of country `c` in the world tier), `border` (between `a` and `b` in the
 * world tier; with neighbour `n` in a country's tier), or `state` (a division edge).
 */
export interface LineProps {
  readonly k: 'coast' | 'border' | 'state';
  readonly c?: string;
  readonly a?: string;
  readonly b?: string;
  readonly n?: string;
}

type Areas = GeoJSON.Polygon | GeoJSON.MultiPolygon;
export type CountryFeature = GeoJSON.Feature<Areas, CountryProps>;
export type DivisionFeature = GeoJSON.Feature<Areas, DivisionProps>;
export type LineFeature = GeoJSON.Feature<GeoJSON.MultiLineString, LineProps>;

export interface WorldTier {
  readonly countries: readonly CountryFeature[];
  readonly lines: readonly LineFeature[];
}

/** A close-tier piece's entry in its country's file: one division, or a country's remainder. */
export interface Chunk {
  readonly id: string;
  /** `[west, south, east, north]`. */
  readonly bbox: readonly [number, number, number, number];
}

/** A close-tier area: one cell, `c` its country and `s` its division (if any). */
export interface CellProps {
  readonly c: string | null;
  readonly s: string | null;
}
export type CellFeature = GeoJSON.Feature<Areas, CellProps>;

export interface CloseChunk {
  readonly owner: string;
  readonly id: string;
  readonly areas: readonly CellFeature[];
  readonly lines: readonly LineFeature[];
}

export interface CountryTier {
  readonly code: string;
  /** The close tier's pieces of this country. */
  readonly chunks: readonly Chunk[];
  /** The country's own outline (two features share a code in one case: Australia). */
  readonly country: readonly CountryFeature[];
  readonly states: readonly DivisionFeature[];
  readonly lines: readonly LineFeature[];
}

/** Each tier's deepest zoom; the next tier starts one zoom deeper. */
/** The light world tier's deepest zoom: the full world tier is loaded beyond it. */
export const LOW_TO = manifest.tiers.low.maxZoom;
export const WORLD_TO = manifest.tiers.world.maxZoom;
export const COUNTRY_FROM = WORLD_TO + 1;
/** The close tier, the geofence editor only (the visit map stops at the country tier). */
export const CLOSE_FROM = manifest.tiers.country.maxZoom + 1;

const ROOT = `/geo/${manifest.version}`;

type Box = readonly [number, number, number, number];

/** Whether a country (or a GeoNames country with divisions) has its own tier. */
export function hasCountryTier(code: string): boolean {
  return Object.hasOwn(manifest.countries, code);
}

function boxOf(code: string): Box | null {
  const entry = (manifest.countries as Record<string, { readonly bbox: readonly number[] }>)[code];
  const [w, s, e, n] = entry?.bbox ?? [];
  return w === undefined || s === undefined || e === undefined || n === undefined
    ? null
    : [w, s, e, n];
}

/**
 * The countries whose box meets a view (`[west, south, east, north]`). A view or a box may run
 * past 180° (Fiji is stored from 174°E to 182°E), so the box is also tried a world either side.
 */
export function countriesIn(view: Box): string[] {
  const [w, s, e, n] = view;
  const meets = ([bw, bs, be, bn]: Box): boolean =>
    [-360, 0, 360].some((dx) => bw + dx <= e && be + dx >= w) && bs <= n && bn >= s;
  return Object.keys(manifest.countries).filter((code) => {
    const box = boxOf(code);
    return box !== null && meets(box);
  });
}

/**
 * A country's close-tier pieces that meet a view widened by a view's width and height either
 * way, so a pan rarely reaches a piece that has not arrived.
 */
export function chunksIn(tier: CountryTier, view: Box): string[] {
  const [w, s, e, n] = view;
  const dx = e - w;
  const dy = n - s;
  const wide: Box = [w - dx, s - dy, e + dx, n + dy];
  return tier.chunks
    .filter(
      ({ bbox: [bw, bs, be, bn] }) =>
        [-360, 0, 360].some((x) => bw + x <= wide[2] && be + x >= wide[0]) &&
        bs <= wide[3] &&
        bn >= wide[1],
    )
    .map((c) => c.id);
}

/** Whether a close-tier piece draws a line: a line two drawn pieces share is drawn by one. */
export function chunkDraws(owner: string, line: LineProps, drawn: ReadonlySet<string>): boolean {
  if (line.k === 'coast' || line.n === undefined || !drawn.has(line.n)) return true;
  return owner < line.n;
}

/** Whether the world tier draws a line, when `tiered` countries are drawn from their own tier. */
export function worldDraws(line: LineProps, tiered: ReadonlySet<string>): boolean {
  if (line.k === 'coast') return line.c === undefined || !tiered.has(line.c);
  return (
    !(line.a !== undefined && tiered.has(line.a)) && !(line.b !== undefined && tiered.has(line.b))
  );
}

/**
 * Whether country `owner`'s tier draws a line. A border two loaded countries share is drawn by
 * one of them only; a country shown alone draws its whole outline.
 */
export function countryDraws(
  owner: string,
  line: LineProps,
  tiered: ReadonlySet<string>,
  alone = false,
): boolean {
  if (line.k !== 'border' || alone || line.n === undefined || !tiered.has(line.n)) return true;
  return owner < line.n;
}

/** Decoded tiers, kept for the life of the page: a few MB at most, fetched once each. */
const decoded = new Map<string, WorldTier | CountryTier>();
const decodedClose = new Map<string, CloseChunk>();

interface Request {
  readonly path: string;
  readonly objects: readonly string[];
  readonly signal: AbortSignal;
  readonly resolve: (value: Decoded | Promise<Decoded>) => void;
  readonly reject: (error: Error) => void;
}

/** The decode worker, one per page: undefined until first asked for, null if it cannot run. */
let worker: Worker | null | undefined;
const pending = new Map<number, Request>();
let nextId = 0;

async function loadHere(
  path: string,
  objects: readonly string[],
  signal: AbortSignal,
): Promise<Decoded> {
  const response = await fetch(`${ROOT}/${path}`, { signal });
  if (!response.ok) throw new Error(`${path}: ${String(response.status)}`);
  return decodeTopology(await response.json(), objects);
}

function decodeWorker(): Worker | null {
  if (worker !== undefined) return worker;
  try {
    const made = new Worker(new URL('./boundaries.worker.ts', import.meta.url), { type: 'module' });
    made.onmessage = (
      event: MessageEvent<{ id: number; ok: boolean; error?: string } & Decoded>,
    ) => {
      const { id } = event.data;
      const waiting = pending.get(id);
      pending.delete(id);
      if (waiting === undefined) return;
      if (event.data.ok) waiting.resolve(event.data);
      else waiting.reject(new Error(event.data.error ?? 'boundary file failed'));
    };
    // Its script did not load or start: it will never answer, so everything waiting on it,
    // and everything after, is decoded here.
    made.onerror = () => {
      worker = null;
      made.terminate();
      for (const r of pending.values()) r.resolve(loadHere(r.path, r.objects, r.signal));
      pending.clear();
    };
    worker = made;
  } catch {
    worker = null;
  }
  return worker;
}

/**
 * Fetch and decode a tier file, in the decode worker where it can run, else here. `signal`
 * cancels the request; the promise then rejects.
 */
async function load(
  path: string,
  objects: readonly string[],
  signal: AbortSignal,
): Promise<Decoded> {
  const w = decodeWorker();
  if (w === null) return loadHere(path, objects, signal);
  const id = (nextId += 1);
  return new Promise<Decoded>((resolve, reject) => {
    pending.set(id, { path, objects, signal, resolve, reject });
    w.postMessage({ id, url: `${ROOT}/${path}`, objects });
    signal.addEventListener('abort', () => {
      if (!pending.delete(id)) return;
      w.postMessage({ abort: id });
      reject(new Error(`${path}: cancelled`));
    });
  });
}

const named = (d: Decoded, name: string): readonly GeoJSON.Feature[] => d.objects[name] ?? [];

const worlds = new Map<string, Promise<WorldTier>>();

/** A world tier, fetched once per page whoever asks first (never cancelled: every map needs it). */
function worldTier(kind: 'low' | 'world'): Promise<WorldTier> {
  let pending = worlds.get(kind);
  if (pending === undefined) {
    pending = load(`${kind}.json`, ['countries', 'lines'], new AbortController().signal).then(
      (d) => ({
        countries: named(d, 'countries') as readonly CountryFeature[],
        lines: named(d, 'lines') as readonly LineFeature[],
      }),
    );
    pending.catch(() => worlds.delete(kind));
    worlds.set(kind, pending);
  }
  return pending;
}

/**
 * Start on the world tiers as soon as a map's code loads, while the page is still waiting for
 * the data the map will show: the map no longer waits for the outlines after that.
 */
export function prefetchWorld(
  kinds: readonly ('low' | 'world')[],
  countries: readonly string[] = [],
): void {
  if (typeof Worker === 'undefined') return;
  const first = kinds.map((kind) => worldTier(kind).catch(() => undefined));
  // Then, once the world is in, the countries most likely to be opened (India first: the
  // product's primary audience), so opening one only has to draw it.
  void Promise.all(first)
    .then(() => new TierLoader().countries(countries))
    .catch(() => undefined);
}

/**
 * One map's loader. A new request for countries cancels the ones still in flight that the new
 * view no longer needs; answers come only when every file of a request has arrived.
 */
export class TierLoader {
  private readonly inflight = new Map<
    string,
    { controller: AbortController; promise: Promise<CountryTier> }
  >();
  private readonly closeInflight = new Map<string, AbortController>();
  private readonly mine = new AbortController();

  /** The light world tier (zoom 1-2) or the full one (zoom 3-4), shared by every map. */
  world(kind: 'low' | 'world' = 'world'): Promise<WorldTier> {
    return worldTier(kind);
  }

  /** The tiers of `codes` (those that have one), all or nothing. */
  async countries(codes: readonly string[]): Promise<ReadonlyMap<string, CountryTier>> {
    const wanted = codes.filter(hasCountryTier);
    for (const [code, entry] of this.inflight) {
      if (!wanted.includes(code)) {
        entry.controller.abort();
        this.inflight.delete(code);
      }
    }
    const tiers = await Promise.all(wanted.map((code) => this.country(code)));
    return new Map(tiers.map((t) => [t.code, t]));
  }

  private country(code: string): Promise<CountryTier> {
    const path = `c/${code}.json`;
    const hit = decoded.get(path);
    if (hit !== undefined) return Promise.resolve(hit as CountryTier);
    const running = this.inflight.get(code);
    if (running !== undefined) return running.promise;
    const controller = new AbortController();
    const promise = load(path, ['country', 'states', 'lines'], controller.signal)
      .then((d) => {
        const tier: CountryTier = {
          code,
          chunks: d.chunks as Chunk[],
          country: named(d, 'country') as readonly CountryFeature[],
          states: named(d, 'states') as readonly DivisionFeature[],
          lines: named(d, 'lines') as readonly LineFeature[],
        };
        decoded.set(path, tier);
        return tier;
      })
      .finally(() => {
        if (this.inflight.get(code)?.controller === controller) this.inflight.delete(code);
      });
    this.inflight.set(code, { controller, promise });
    return promise;
  }

  /** Close-tier pieces (`owner/id`), all or nothing; pieces no longer wanted are cancelled. */
  async close(keys: readonly string[]): Promise<ReadonlyMap<string, CloseChunk>> {
    for (const [key, controller] of this.closeInflight) {
      if (!keys.includes(key)) {
        controller.abort();
        this.closeInflight.delete(key);
      }
    }
    const chunks = await Promise.all(
      keys.map(async (key) => {
        const path = `z/${key}.json`;
        const hit = decodedClose.get(path);
        if (hit !== undefined) return hit;
        const controller = this.closeInflight.get(key) ?? new AbortController();
        this.closeInflight.set(key, controller);
        try {
          const d = await load(path, ['areas', 'lines'], controller.signal);
          const [owner = '', id = ''] = key.split('/');
          const chunk: CloseChunk = {
            owner,
            id,
            areas: named(d, 'areas') as readonly CellFeature[],
            lines: named(d, 'lines') as readonly LineFeature[],
          };
          decodedClose.set(path, chunk);
          return chunk;
        } finally {
          if (this.closeInflight.get(key) === controller) this.closeInflight.delete(key);
        }
      }),
    );
    return new Map(chunks.map((c) => [`${c.owner}/${c.id}`, c]));
  }

  /** Cancel everything in flight (the map is going away). */
  dispose(): void {
    this.mine.abort();
    for (const entry of this.inflight.values()) entry.controller.abort();
    this.inflight.clear();
    for (const controller of this.closeInflight.values()) controller.abort();
    this.closeInflight.clear();
  }
}

/** How near 180° a feature must reach for a copy on the other side of the seam. */
const SEAM = 40;

function shifted<F extends GeoJSON.Feature>(f: F, dx: number): F {
  const move = (c: unknown): unknown =>
    Array.isArray(c) && typeof c[0] === 'number'
      ? [c[0] + dx, ...(c.slice(1) as number[])]
      : Array.isArray(c)
        ? c.map(move)
        : c;
  const geometry = f.geometry as GeoJSON.Polygon | GeoJSON.MultiPolygon | GeoJSON.MultiLineString;
  return {
    ...f,
    geometry: { ...geometry, coordinates: move(geometry.coordinates) },
  };
}

function extent(f: GeoJSON.Feature): readonly [number, number] {
  let west = Infinity;
  let east = -Infinity;
  const walk = (c: unknown): void => {
    if (!Array.isArray(c)) return;
    if (typeof c[0] === 'number') {
      west = Math.min(west, c[0]);
      east = Math.max(east, c[0]);
      return;
    }
    for (const x of c) walk(x);
  };
  walk((f.geometry as { coordinates?: unknown }).coordinates);
  return [west, east];
}

const copies = new WeakMap<readonly GeoJSON.Feature[], readonly GeoJSON.Feature[]>();

/**
 * Copies, a world to the east or west, of the features that reach within 40° of 180°. Leaflet
 * draws a shape once, at its own longitude, so without them a view across the date line showed
 * Chukotka or Alaska but never both. Drawn only: never fitted to, named or counted.
 */
export function acrossTheSeam<F extends GeoJSON.Feature>(features: readonly F[]): readonly F[] {
  const hit = copies.get(features);
  if (hit !== undefined) return hit as readonly F[];
  const out: F[] = [];
  for (const f of features) {
    const [west, east] = extent(f);
    if (east > 180 - SEAM) out.push(shifted(f, -360));
    if (west < -180 + SEAM) out.push(shifted(f, 360));
  }
  copies.set(features, out);
  return out;
}
