/**
 * The geofence editor's map (DESIGN §16, ADR-0020): the M5 outlines, no tiles, and the
 * drawing tools of Leaflet-Geoman (CSP-clean in three engines, ADR-0020 "Spike results").
 *
 * **What is drawn is the editor's state, not Geoman's.** A shape Geoman creates is read back
 * into a ring or a circle, handed to the editor, and removed; the map then draws the shape
 * from the editor's state. So typed coordinates, an imported shape and a drawn one are one
 * thing, and the map never holds a second, divergent copy.
 *
 * **Two views** (owner, 2026-10-06). With no country chosen, the world: every country, named,
 * no cities; clicking a country opens it. With a country chosen, that country alone: its
 * states and union territories, named, and its cities and towns. Clicking a division toggles
 * `IN|Karnataka` (Pick regions). A division's key comes from the region catalogue by its
 * GeoNames code, so the key is spelled exactly as the engine spells a strict state.
 *
 * **Names are printed on the map, never hover tooltips**: a sticky tooltip outlived the layer
 * it belonged to when the outlines were redrawn under the pointer, and stayed on screen (E58).
 * Area names and city names share one collision pass, largest first, so none overlap.
 *
 * Zoom stops at 9: the outlines are simplified to about 1 km, a few pixels at that zoom, and
 * past it they stop being truthful (ADR-0020 decision 1). Precise shapes are typed.
 *
 * Loaded lazily with the editor, so Geoman's 74 KB never reaches another page (UI-24
 * exception, DESIGN §16).
 */

import 'leaflet/dist/leaflet.css';
import '@geoman-io/leaflet-geoman-free/dist/leaflet-geoman.css';
import { useCallback, useEffect, useRef, useState } from 'react';
import L from 'leaflet';
import '@geoman-io/leaflet-geoman-free';
import { Alert } from '@/components/ui';
import { countryName } from '@/format';
import { palette } from '@/theme';
import {
  chunkDraws,
  COUNTRY_FROM,
  countriesIn,
  countryDraws,
  prefetchWorld,
  worldDraws,
  type CountryFeature,
  type LineProps,
} from './boundaries';
import { areaLayer, canvasFor, lineLayer, outlineLayer } from './crisp';
import { sharedWeight } from './ink';
import { homeRing, nearestLng, worldsIn } from './worlds';
import { useBoundaries, type View } from './useBoundaries';

export type Tool = 'select' | 'regions' | 'polygon' | 'circle' | 'edit' | 'move';

// The editor opens on the world at zoom 2: the light tier, fetched as the editor loads, then
// India's own tier, the country most often opened.
prefetchWorld(['low'], ['IN']);

/** `[lat, lng]` pairs, the exterior ring, not closed. */
export type Ring = readonly (readonly [number, number])[];

export interface CircleShape {
  readonly lat: number;
  readonly lng: number;
  readonly radius_m: number;
}

/** A city or town for context (API §9 `/places`): never interactive, never a geofence. */
export interface MapPlace {
  readonly name: string;
  readonly lat: number;
  readonly lng: number;
  readonly tier: 'metro' | 'tier1' | 'tier2' | 'tier3';
}

export interface GeofenceMapProps {
  readonly tool: Tool;
  /** The chosen country's cities and towns, largest first. */
  readonly places: readonly MapPlace[];
  readonly regionKeys: readonly string[];
  /** The country opened on the map, or null for the world view. */
  readonly focusCountry: string | null;
  /** A country was clicked in the world view: open it. */
  readonly onFocusCountry: (country: string) => void;
  /** GeoNames admin1 code (`IN.19`) to region key (`IN|Karnataka`), from the catalogue. */
  readonly keyByCode: ReadonlyMap<string, string>;
  readonly ring: Ring | null;
  readonly circle: CircleShape | null;
  /** Where the server said the ring crosses itself (API §12 `location`). */
  readonly errorAt: { readonly lat: number; readonly lng: number } | null;
  readonly onToggleRegion: (key: string) => void;
  readonly onRing: (ring: Ring) => void;
  readonly onCircle: (circle: CircleShape) => void;
  /** A draw tool finished: the editor returns to Select. */
  readonly onToolDone: () => void;
}

type Areas = GeoJSON.Polygon | GeoJSON.MultiPolygon;

/** Where an area's name goes: the centre of its largest part, and that part's extent. */
interface Anchor {
  readonly name: string;
  readonly lat: number;
  readonly lng: number;
  readonly south: number;
  readonly west: number;
  readonly north: number;
  readonly east: number;
  readonly kind: 'country' | 'division';
}

function anchorOf(g: GeoJSON.Geometry, name: string, kind: Anchor['kind']): Anchor | null {
  const parts =
    g.type === 'Polygon' ? [g.coordinates] : g.type === 'MultiPolygon' ? g.coordinates : [];
  let best: { south: number; west: number; north: number; east: number } | null = null;
  let bestArea = -1;
  for (const part of parts) {
    const ring = part[0] ?? [];
    if (ring.length === 0) continue;
    let south = 90;
    let west = 180;
    let north = -90;
    let east = -180;
    for (const position of ring) {
      const [lng = 0, lat = 0] = position;
      south = Math.min(south, lat);
      north = Math.max(north, lat);
      west = Math.min(west, lng);
      east = Math.max(east, lng);
    }
    const area =
      (north - south) * (east - west) * Math.cos((((north + south) / 2) * Math.PI) / 180);
    if (area > bestArea) {
      bestArea = area;
      best = { south, west, north, east };
    }
  }
  if (best === null) return null;
  return {
    ...best,
    name,
    kind,
    lat: (best.south + best.north) / 2,
    lng: (best.west + best.east) / 2,
  };
}

function ringOf(layer: L.Polygon): Ring {
  const rings = layer.getLatLngs() as L.LatLng[][];
  return homeRing((rings[0] ?? []).map((p) => [p.lat, p.lng] as const));
}

const MAX_ZOOM = 9;
/** A shape smaller than this on screen is zoomed to, so it can be seen and edited. */
const MIN_SHAPE_PX = 40;

/**
 * Layer order, bottom to top (ERRORS E57). Leaflet puts every vector layer in one pane,
 * ordered by when it was added -- so outlines redrawn after a shape (a theme change, a region
 * toggle) painted their opaque land over it. Fixed panes make the order structural.
 */
const OUTLINE_PANE = 'geofence-outlines';
/** Coasts and borders, each drawn once, over the areas (which have no stroke; ADR-0041). */
const LINE_PANE = 'geofence-lines';
/** Selection and hover outlines, over the lines. */
const HIGHLIGHT_PANE = 'geofence-highlights';
const PLACE_PANE = 'geofence-places';
const PANE_Z = {
  [OUTLINE_PANE]: '350',
  [LINE_PANE]: '355',
  [HIGHLIGHT_PANE]: '360',
  [PLACE_PANE]: '380',
} as const; // overlayPane is 400

/** The zoom at which each tier appears, and at which its name appears (DESIGN §16). */
const SHOWN_AT = { metro: 0, tier1: 5, tier2: 6, tier3: 7 } as const;
const NAMED_AT = { metro: 0, tier1: 6, tier2: 7, tier3: 8 } as const;
const DOT = { metro: 5, tier1: 4, tier2: 3, tier3: 2.5 } as const;
/** A label's footprint for collision checks: the meta size (12 px) is about 7 px a letter. */
const LABEL_H = 14;
const LABEL_CHAR_W = 7;
/** Area names are smaller spaced capitals: about 7.5 px a letter. */
const AREA_CHAR_W = 7.5;

/**
 * Cities and area names, drawn on one canvas in the places pane (E59).
 *
 * Layout per redraw, all in screen pixels and only for what is on screen (plus a margin):
 * every visible city's dot reserves its own box; then metro names; then area names, largest
 * area first, centred or nudged a line up or down, never over a dot, and only where the area
 * has room; then the other cities' names, right of the dot or else left. A uniform grid keeps
 * the collision test near-constant per label instead of a scan of every label placed.
 */
class NameLayer extends L.Layer {
  private canvas: HTMLCanvasElement | null = null;
  private frame = 0;
  /** The view the canvas was last drawn for, so a zoom can scale it from there. */
  private drawnCenter: L.LatLng | null = null;
  private drawnZoom = 0;

  constructor(
    private readonly places: readonly MapPlace[],
    private readonly anchors: readonly Anchor[],
  ) {
    super({ pane: PLACE_PANE });
  }

  override onAdd(map: L.Map): this {
    // leaflet-zoom-animated: the transform set on 'zoomanim' is transitioned by Leaflet's own
    // zoom animation, as its canvas renderer's is.
    const canvas = L.DomUtil.create(
      'canvas',
      'name-canvas leaflet-zoom-animated',
      map.getPane(PLACE_PANE),
    );
    this.canvas = canvas;
    map.on('move zoomend resize viewreset', this.schedule);
    // While zooming the names grow or shrink with the map and are redrawn crisp at the end.
    // Hiding them instead made every zoom step blink (owner report, E60).
    map.on('zoomanim', this.onZoomAnim);
    map.on('zoom', this.onZoom);
    this.redraw();
    return this;
  }

  override onRemove(map: L.Map): this {
    map.off('move zoomend resize viewreset', this.schedule);
    map.off('zoomanim', this.onZoomAnim);
    map.off('zoom', this.onZoom);
    if (this.frame !== 0) L.Util.cancelAnimFrame(this.frame);
    this.canvas?.remove();
    this.canvas = null;
    return this;
  }

  private readonly onZoomAnim = (event: L.ZoomAnimEvent): void => {
    this.scaleTo(event.center, event.zoom);
  };

  private readonly onZoom = (): void => {
    const map = this._map as L.Map | undefined;
    if (map !== undefined) this.scaleTo(map.getCenter(), map.getZoom());
  };

  /**
   * Scale the canvas as drawn to where the map is zooming: Leaflet's Renderer
   * `_updateTransform`, without its private API. Undone by the next redraw.
   */
  private scaleTo(center: L.LatLng, zoom: number): void {
    const map = this._map as L.Map | undefined;
    const canvas = this.canvas;
    if (map === undefined || canvas === null || this.drawnCenter === null) return;
    const scale = map.getZoomScale(zoom, this.drawnZoom);
    const half = map.getSize().divideBy(2);
    const panePos = L.DomUtil.getPosition(map.getPane('mapPane') ?? canvas);
    const origin = map.project(center, zoom).subtract(half).add(panePos).round();
    const offset = half
      .multiplyBy(-scale)
      .add(map.project(this.drawnCenter, zoom))
      .subtract(origin);
    L.DomUtil.setTransform(canvas, offset, scale);
  }

  private readonly schedule = (): void => {
    if (this.frame !== 0) return;
    this.frame = L.Util.requestAnimFrame(() => {
      this.frame = 0;
      this.redraw();
    });
  };

  private redraw(): void {
    const map = this._map as L.Map | undefined;
    const canvas = this.canvas;
    if (map === undefined || canvas === null) return;
    this.drawnCenter = map.getCenter();
    this.drawnZoom = map.getZoom();
    const size = map.getSize();
    const ratio = window.devicePixelRatio || 1;
    if (canvas.width !== size.x * ratio || canvas.height !== size.y * ratio) {
      canvas.width = size.x * ratio;
      canvas.height = size.y * ratio;
      // CSSOM, not a style attribute: allowed by the CSP.
      canvas.style.width = `${String(size.x)}px`;
      canvas.style.height = `${String(size.y)}px`;
    }
    // The canvas covers the visible map, wherever the pane has been panned to.
    L.DomUtil.setPosition(canvas, map.containerPointToLayerPoint([0, 0]));
    const ctx = canvas.getContext('2d');
    if (ctx === null) return;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, size.x, size.y);

    const p = palette();
    const root = getComputedStyle(document.documentElement);
    const sea = root.getPropertyValue('--map-sea').trim() || p.surface;
    const land = root.getPropertyValue('--map-land').trim() || p.surface2;
    const font = getComputedStyle(canvas).fontFamily || 'sans-serif';
    const zoom = map.getZoom();
    const view = map.getBounds().pad(0.1);
    const taken = new Grid(64);
    let named = 0;
    let areas = 0;
    const metros: string[] = [];

    // A name is drawn on every repeat of the world in view, as its area is (ERRORS E113).
    const repeats = (lat: number, lng: number): number[] =>
      lat < view.getSouth() || lat > view.getNorth()
        ? []
        : worldsIn(lng, lng, view.getWest(), view.getEast(), 360).map((k) => k * 360);
    const visible = this.places
      .filter((pl) => zoom >= SHOWN_AT[pl.tier])
      .flatMap((pl) =>
        repeats(pl.lat, pl.lng).map((dx) => ({
          place: pl,
          at: map.latLngToContainerPoint([pl.lat, pl.lng + dx]),
        })),
      );
    for (const { place, at } of visible) {
      const r = DOT[place.tier] + 1;
      taken.add(L.bounds([at.x - r, at.y - r], [at.x + r, at.y + r]));
    }

    const text = (
      value: string,
      x: number,
      y: number,
      align: CanvasTextAlign,
      colour: string,
      halo: string,
      weight: number,
      px: number,
    ): void => {
      ctx.font = `${String(weight)} ${String(px)}px ${font}`;
      ctx.textAlign = align;
      ctx.textBaseline = 'middle';
      ctx.lineJoin = 'round';
      ctx.lineWidth = 3;
      ctx.strokeStyle = halo;
      ctx.strokeText(value, x, y);
      ctx.fillStyle = colour;
      ctx.fillText(value, x, y);
    };

    const nameCity = (place: MapPlace, at: L.Point): void => {
      if (zoom < NAMED_AT[place.tier]) return;
      const width = 6 + place.name.length * LABEL_CHAR_W;
      const top = at.y - LABEL_H / 2 - 2;
      const bottom = at.y + LABEL_H / 2 + 2;
      const right = L.bounds([at.x + 2, top], [at.x + 2 + width, bottom]);
      const left = L.bounds([at.x - 2 - width, top], [at.x - 2, bottom]);
      const dot = L.bounds(
        [at.x - DOT[place.tier] - 1, at.y - DOT[place.tier] - 1],
        [at.x + DOT[place.tier] + 1, at.y + DOT[place.tier] + 1],
      );
      const metro = place.tier === 'metro';
      for (const [box, x, align] of [
        [right, at.x + DOT[place.tier] + 4, 'left'],
        [left, at.x - DOT[place.tier] - 4, 'right'],
      ] as const) {
        if (taken.free(box, dot)) {
          taken.add(box);
          text(place.name, x, at.y, align, metro ? p.text : p.muted, sea, metro ? 600 : 400, 12);
          named += 1;
          if (metro) metros.push(place.name);
          return;
        }
      }
    };

    for (const { place, at } of visible) if (place.tier === 'metro') nameCity(place, at);

    const extent = (x: Anchor): number => (x.north - x.south) * (x.east - x.west);
    const shown = [...this.anchors]
      .sort((x, y) => extent(y) - extent(x))
      .flatMap((a) =>
        repeats(a.lat, a.lng).map((dx) => ({
          ...a,
          lng: a.lng + dx,
          west: a.west + dx,
          east: a.east + dx,
        })),
      );
    for (const anchor of shown) {
      const at = map.latLngToContainerPoint([anchor.lat, anchor.lng]);
      const ne = map.latLngToContainerPoint([anchor.north, anchor.east]);
      const sw = map.latLngToContainerPoint([anchor.south, anchor.west]);
      const country = anchor.kind === 'country';
      const value = country ? anchor.name : anchor.name.toUpperCase();
      const width = value.length * AREA_CHAR_W;
      if (Math.abs(ne.x - sw.x) < width * 0.8 || Math.abs(ne.y - sw.y) < LABEL_H) continue;
      for (const dy of [0, -LABEL_H, LABEL_H]) {
        const box = L.bounds(
          [at.x - width / 2, at.y + dy - LABEL_H / 2],
          [at.x + width / 2, at.y + dy + LABEL_H / 2],
        );
        if (!taken.free(box)) continue;
        taken.add(box);
        text(
          value,
          at.x,
          at.y + dy,
          'center',
          country ? p.muted : p.subtle,
          land,
          500,
          country ? 12 : 11,
        );
        areas += 1;
        break;
      }
    }

    for (const { place, at } of visible) if (place.tier !== 'metro') nameCity(place, at);

    // Dots last, over every name's halo.
    for (const { place, at } of visible) {
      const metro = place.tier === 'metro';
      ctx.beginPath();
      ctx.arc(at.x, at.y, DOT[place.tier], 0, Math.PI * 2);
      ctx.fillStyle = metro ? p.text : p.muted;
      ctx.globalAlpha = 0.9;
      ctx.fill();
      ctx.globalAlpha = 1;
    }
    // For tests and for anyone inspecting the map: what is on it, without a DOM per name.
    canvas.dataset['dots'] = String(visible.length);
    canvas.dataset['named'] = String(named);
    canvas.dataset['areas'] = String(areas);
    canvas.dataset['metros'] = metros.join('|');
  }
}

/** Boxes bucketed into square cells, so a collision test looks only at its neighbours. */
class Grid {
  private readonly cells = new Map<string, L.Bounds[]>();

  constructor(private readonly size: number) {}

  private keys(box: L.Bounds): string[] {
    const min = box.min ?? L.point(0, 0);
    const max = box.max ?? L.point(0, 0);
    const out: string[] = [];
    for (let x = Math.floor(min.x / this.size); x <= Math.floor(max.x / this.size); x += 1) {
      for (let y = Math.floor(min.y / this.size); y <= Math.floor(max.y / this.size); y += 1) {
        out.push(`${String(x)}:${String(y)}`);
      }
    }
    return out;
  }

  add(box: L.Bounds): void {
    for (const key of this.keys(box)) {
      const cell = this.cells.get(key);
      if (cell === undefined) this.cells.set(key, [box]);
      else cell.push(box);
    }
  }

  /** Whether `box` overlaps nothing, ignoring `except` (a label's own dot). */
  free(box: L.Bounds, except?: L.Bounds): boolean {
    for (const key of this.keys(box)) {
      for (const other of this.cells.get(key) ?? []) {
        if (other !== except && !sameBox(other, except) && other.intersects(box)) return false;
      }
    }
    return true;
  }
}

function sameBox(a: L.Bounds, b: L.Bounds | undefined): boolean {
  return (
    b !== undefined &&
    a.min?.x === b.min?.x &&
    a.min?.y === b.min?.y &&
    a.max?.x === b.max?.x &&
    a.max?.y === b.max?.y
  );
}

export default function GeofenceMap(props: GeofenceMapProps): React.JSX.Element {
  const element = useRef<HTMLDivElement | null>(null);
  const map = useRef<L.Map | null>(null);
  const [instance, setInstance] = useState<L.Map | null>(null);
  const latest = useRef(props);
  latest.current = props;
  const [themeTick, setThemeTick] = useState(0);

  // --- the map, once -------------------------------------------------------
  useEffect(() => {
    if (element.current === null) return undefined;
    const instance = L.map(element.current, {
      center: [22, 80],
      zoom: 4,
      minZoom: 2,
      maxZoom: MAX_ZOOM,
      // Quarter steps when fitting, so a country fills the map rather than half of it; the
      // buttons and the wheel still move a whole step.
      zoomSnap: 0.25,
      zoomDelta: 1,
      worldCopyJump: true,
      keyboard: true,
      // The wheel scrolls the page past the map; it zooms only while the map has focus (a
      // click, a drawing tool's first click, or Tab), as on the visit map (ERRORS E109).
      scrollWheelZoom: false,
    });
    instance.on('focus', () => {
      instance.scrollWheelZoom.enable();
    });
    instance.on('blur', () => {
      instance.scrollWheelZoom.disable();
    });
    for (const [name, z] of Object.entries(PANE_Z)) {
      // CSSOM, not a style attribute: allowed by the CSP (as VisitMap's points pane).
      const pane = instance.createPane(name);
      pane.style.zIndex = z;
    }
    instance.attributionControl.setPrefix(false);
    instance.attributionControl.addAttribution(
      // Close zoom draws OpenStreetMap's coastline (ADR-0041), which ODbL requires credited.
      'Boundaries: <a href="https://www.naturalearthdata.com/">Natural Earth</a> · Coast: © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a> · Names: <a href="https://www.geonames.org/">GeoNames</a>',
    );
    // Geoman's own toolbar is not used: the editor's tool rail drives it (DESIGN §16).
    instance.pm.setGlobalOptions({ snappable: false });
    instance.on('pm:create', (event: { layer: L.Layer }) => {
      const { layer } = event;
      const p = latest.current;
      if (layer instanceof L.Circle) {
        const c = layer.getLatLng();
        p.onCircle({
          lat: c.lat,
          lng: nearestLng(c.lng, 0),
          radius_m: Math.round(layer.getRadius()),
        });
      } else if (layer instanceof L.Polygon) {
        p.onRing(ringOf(layer));
      }
      instance.removeLayer(layer);
      p.onToolDone();
    });
    map.current = instance;
    setInstance(instance);
    const onTheme = (): void => {
      setThemeTick((n) => n + 1);
    };
    window.addEventListener('tracelet:theme', onTheme);
    return () => {
      window.removeEventListener('tracelet:theme', onTheme);
      instance.remove();
      map.current = null;
      setInstance(null);
    };
  }, []);

  // --- outlines and region picking -----------------------------------------
  const { tool, regionKeys, focusCountry, keyByCode } = props;
  const fittedCountry = useRef<string | null | undefined>(undefined);
  const [anchors, setAnchors] = useState<readonly Anchor[]>([]);
  // The opened country comes from its own tier; in the world view, so does every country in
  // view from zoom 5 (ADR-0041).
  const want = useCallback(
    (view: View): readonly string[] =>
      focusCountry !== null
        ? [focusCountry]
        : view.zoom >= COUNTRY_FROM
          ? countriesIn(view.box)
          : [],
    [focusCountry],
  );
  // With a country open, the world tier only stands in until that country's own arrives.
  const { world, tiers, close, error } = useBoundaries(
    instance,
    want,
    focusCountry ?? '',
    true,
    focusCountry === null,
  );
  const loadError = error ? 'the outlines did not load' : null;
  useEffect(() => {
    const instance = map.current;
    if (instance === null || world === null) return undefined;
    const p = palette();
    const selected = new Set(regionKeys);
    // Countries some of whose states are picked: outlined in the world view, not filled.
    const partly = new Set(regionKeys.filter((k) => k.includes('|')).map((k) => k.split('|')[0]));
    const picking = tool === 'regions';
    const worldView = focusCountry === null;
    const opening = worldView && (tool === 'select' || tool === 'regions');
    const group = L.layerGroup().addTo(instance);
    const highlights = L.layerGroup().addTo(instance);
    const focusTier = focusCountry === null ? undefined : tiers.get(focusCountry);
    const tiered: ReadonlySet<string> = worldView ? new Set(tiers.keys()) : new Set();
    // From zoom 8, countries whose close pieces have all arrived are drawn from them.
    const chunks = close === null ? [] : [...close.values()];
    const fromClose = new Set(chunks.map((c) => c.owner));
    // A heavy division comes as several files (`CA.14~0`, `CA.14~1`): one piece for borders.
    const base = (id: string): string => id.split('~')[0] ?? id;
    const drawnChunks = new Set(chunks.map((c) => base(c.id)));
    const closeFocus = focusCountry !== null && fromClose.has(focusCountry);

    // Areas carry fill only; their outlines are the lines below, drawn once each.
    const fill = (key: string | null, division: boolean, interactive: boolean): L.PathOptions => {
      const on = key !== null && selected.has(key);
      return {
        pane: OUTLINE_PANE,
        renderer: canvasFor(instance, OUTLINE_PANE),
        stroke: false,
        fillColor: on ? p.accentBg : p.mapLand,
        fillOpacity: on ? 0.85 : division ? 0 : 1,
        interactive,
      };
    };
    /** The outline's weight as it was drawn before ADR-0041, which hover and selection keep. */
    const weightOf = (key: string | null, division: boolean): number => {
      const on = key !== null && selected.has(key);
      const part = !division && key !== null && partly.has(key);
      return on ? 2.5 : part ? 1.5 : division ? 0.75 : worldView ? 0.5 : 1;
    };
    // How to draw each area's outline for hover and selection: its own geometry, or, for a
    // country drawn from close pieces, its coast and border lines (a piece's own edges would
    // show its divisions too).
    const painters = new Map<string, ((style: L.PolylineOptions) => L.Layer)[]>();
    const paintable = (
      key: string | null,
      painter: (style: L.PolylineOptions) => L.Layer,
    ): void => {
      if (key === null) return;
      const list = painters.get(key) ?? [];
      list.push(painter);
      painters.set(key, list);
    };
    const outline = (key: string | null, style: L.PolylineOptions): L.Layer[] =>
      key === null ? [] : (painters.get(key) ?? []).map((paint) => paint(style).addTo(highlights));
    /** A hover outline: the sign that a click will do something. */
    const hoverable = (layer: L.Polygon, key: string | null, division: boolean): void => {
      let hovered: L.Layer[] = [];
      layer.on('mouseover', () => {
        hovered = outline(key, {
          pane: HIGHLIGHT_PANE,
          renderer: canvasFor(instance, HIGHLIGHT_PANE),
          color: p.text,
          weight: Math.max(1.5, weightOf(key, division)),
          opacity: 1,
        });
      });
      layer.on('mouseout', () => {
        for (const h of hovered) highlights.removeLayer(h);
        hovered = [];
      });
    };
    const clickable = (layer: L.Polygon, key: string | null, division: boolean): void => {
      if (key === null) return;
      if (opening && !division) {
        hoverable(layer, key, division);
        layer.on('click', (event: L.LeafletMouseEvent) => {
          L.DomEvent.stopPropagation(event);
          latest.current.onFocusCountry(key);
        });
      } else if (picking) {
        if (division) hoverable(layer, key, division);
        layer.on('click', (event: L.LeafletMouseEvent) => {
          L.DomEvent.stopPropagation(event);
          latest.current.onToggleRegion(key);
        });
      }
    };

    const found: Anchor[] = [];
    // The world, or the chosen country alone (owner decision 2026-10-06). Until the chosen
    // country's tier arrives, its outline from the world tier stands in.
    const countryFeatures: readonly CountryFeature[] = worldView
      ? [
          ...world.countries.filter((f) => !tiered.has(f.properties.code)),
          ...[...tiers.values()].filter((t) => !fromClose.has(t.code)).flatMap((t) => t.country),
        ]
      : closeFocus
        ? []
        : (focusTier?.country ?? world.countries.filter((f) => f.properties.code === focusCountry));
    const shown: L.Polygon[] = [];
    for (const f of countryFeatures) {
      const { code } = f.properties;
      const layer = areaLayer(f.geometry, fill(code, false, opening || picking)).addTo(group);
      shown.push(layer);
      paintable(code, (style) => outlineLayer(f.geometry, style));
      clickable(layer, code, false);
    }
    // Close pieces: every cell is its country's land; a division's cell is also its division.
    for (const chunk of chunks) {
      if (!worldView && chunk.owner !== focusCountry) continue;
      const { areas, lines } = chunk;
      for (const cell of areas) {
        const code = cell.properties.c ?? chunk.owner;
        const land = fill(code, false, opening || picking);
        // Neighbouring cells are filled one by one, and the sea showed through the hairline
        // where two antialiased edges meet: opaque land overlaps it, under the line above.
        const sealed: L.PathOptions =
          land.fillOpacity === 1
            ? { ...land, stroke: true, color: p.mapLand, weight: worldView ? 0.5 : 1, opacity: 1 }
            : land;
        const layer = areaLayer(cell.geometry, sealed).addTo(group);
        clickable(layer, code, false);
      }
      for (const line of lines) {
        if (line.properties.k === 'state') continue;
        paintable(chunk.owner, (style) => lineLayer(line.geometry, style));
      }
    }
    // Names in the world view come from the world tier, so they do not move when a country's
    // own tier replaces it.
    if (worldView) {
      for (const f of world.countries) {
        const anchor = anchorOf(f.geometry, countryName(f.properties.code), 'country');
        if (anchor !== null) found.push(anchor);
      }
    }

    const shape = latest.current.ring !== null || latest.current.circle !== null;
    if (fittedCountry.current !== focusCountry && !shape) {
      if (worldView) {
        instance.setView([20, 10], 2, { animate: false });
      } else if (shown.length > 0) {
        const bounds = L.featureGroup(shown).getBounds();
        if (bounds.isValid()) instance.fitBounds(bounds, { padding: [20, 20], animate: false });
      }
    }
    fittedCountry.current = focusCountry;

    // Divisions of the opened country: from its close pieces when drawn from them, else from
    // its tier. Their names always come from the tier, so they stay put.
    for (const f of focusTier?.states ?? []) {
      const anchor = anchorOf(f.geometry, f.properties.name, 'division');
      if (anchor !== null) found.push(anchor);
    }
    const divisions: { readonly code: string; readonly geometry: Areas }[] = closeFocus
      ? chunks
          .filter((c) => c.owner === focusCountry)
          .flatMap((c) => c.areas)
          .flatMap((cell) =>
            cell.properties.s === null
              ? []
              : [{ code: cell.properties.s, geometry: cell.geometry }],
          )
      : (focusTier?.states ?? []).map((f) => ({ code: f.properties.code, geometry: f.geometry }));
    for (const { code, geometry } of divisions) {
      const key = keyByCode.get(code) ?? null;
      const layer = areaLayer(geometry, fill(key, true, picking && key !== null)).addTo(group);
      paintable(key, (style) => outlineLayer(geometry, style));
      clickable(layer, key, true);
    }

    // Selection and "some of its states picked", outlined over everything.
    for (const key of new Set([...selected, ...partly])) {
      if (key === undefined) continue;
      const division = key.includes('|');
      outline(key, {
        pane: HIGHLIGHT_PANE,
        renderer: canvasFor(instance, HIGHLIGHT_PANE),
        color: p.accent,
        weight: weightOf(key, division),
        opacity: 1,
      });
    }

    // Coasts and borders once each, in the widths the outlines had: 0.5 in the world view,
    // 1 for the opened country, 0.75 between its divisions.
    const countryLine: L.PolylineOptions = {
      pane: LINE_PANE,
      renderer: canvasFor(instance, LINE_PANE),
      color: p.borderStrong,
      weight: worldView ? 0.5 : 1,
      opacity: 1,
    };
    const stateLine: L.PolylineOptions = { ...countryLine, weight: sharedWeight(0.75) };
    // In the world view both neighbours stroked a border; an opened country is drawn alone.
    const borderLine: L.PolylineOptions = worldView
      ? { ...countryLine, weight: sharedWeight(0.5) }
      : countryLine;
    const styleOf = (k: LineProps['k']): L.PolylineOptions =>
      k === 'state' ? stateLine : k === 'border' ? borderLine : countryLine;
    if (worldView) {
      for (const line of world.lines) {
        if (worldDraws(line.properties, tiered))
          lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
      }
      for (const t of tiers.values()) {
        if (fromClose.has(t.code)) continue;
        for (const line of t.lines) {
          const { k, n } = line.properties;
          // A border with a country drawn from close pieces is drawn by those pieces.
          if (k === 'state' || (k === 'border' && n !== undefined && fromClose.has(n))) continue;
          if (countryDraws(t.code, line.properties, tiered)) {
            lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
          }
        }
      }
      for (const chunk of chunks) {
        for (const line of chunk.lines) {
          if (line.properties.k === 'state') continue;
          if (chunkDraws(base(chunk.id), line.properties, drawnChunks)) {
            lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
          }
        }
      }
    } else if (closeFocus) {
      for (const chunk of chunks) {
        if (chunk.owner !== focusCountry) continue;
        for (const line of chunk.lines) {
          if (!chunkDraws(base(chunk.id), line.properties, drawnChunks)) continue;
          lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
        }
      }
    } else if (focusTier !== undefined) {
      for (const line of focusTier.lines) {
        lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
      }
    } else {
      for (const line of world.lines) {
        const { c, a, b } = line.properties;
        if (c === focusCountry || a === focusCountry || b === focusCountry) {
          lineLayer(line.geometry, styleOf(line.properties.k)).addTo(group);
        }
      }
    }
    setAnchors(found);
    return () => {
      // On unmount the map's own cleanup ran first (effects clean up in order); touching a
      // removed map throws `_leaflet_pos` (ERRORS E55).
      if (map.current === instance) {
        group.remove();
        highlights.remove();
      }
    };
  }, [tool, regionKeys, focusCountry, keyByCode, themeTick, world, tiers, close]);

  // --- names on the map: areas, then cities and towns, thinned by zoom -----------
  // One canvas for every dot and name (E59). A DOM element per label leaked on each zoom --
  // 1,605 labels for 1,110 cities after five steps -- and Leaflet moved every one of them on
  // every frame of a zoom, which was the stutter. Only what is on screen is drawn, once per
  // animation frame at most, and there is nothing to leak.
  const { places } = props;
  useEffect(() => {
    const instance = map.current;
    if (instance === null) return undefined;
    const layer = new NameLayer(places, anchors);
    layer.addTo(instance);
    return () => {
      if (map.current === instance) layer.remove();
    };
  }, [places, anchors, themeTick]);

  // --- the shape, drawn from state ------------------------------------------
  const { ring, circle, errorAt } = props;
  useEffect(() => {
    const instance = map.current;
    if (instance === null) return undefined;
    const p = palette();
    const shapeStyle: L.PathOptions = {
      color: p.accent,
      weight: 2.5,
      fillColor: p.accent,
      fillOpacity: 0.15,
    };
    let shape: L.Polygon | L.Circle | null = null;
    if (ring !== null && ring.length >= 3) {
      shape = L.polygon(
        ring.map(([lat, lng]) => L.latLng(lat, lng)),
        shapeStyle,
      );
    } else if (circle !== null) {
      shape = L.circle([circle.lat, circle.lng], { ...shapeStyle, radius: circle.radius_m });
    }
    if (shape !== null) {
      shape.addTo(instance);
      const read = (): void => {
        if (shape instanceof L.Circle) {
          const c = shape.getLatLng();
          latest.current.onCircle({
            lat: c.lat,
            lng: nearestLng(c.lng, 0),
            radius_m: Math.round(shape.getRadius()),
          });
        } else if (shape instanceof L.Polygon) {
          latest.current.onRing(ringOf(shape));
        }
      };
      if (tool === 'edit') {
        shape.pm.enable({ allowSelfIntersection: true, snappable: false });
        shape.on('pm:edit', read);
      } else if (tool === 'move') {
        shape.pm.enableLayerDrag();
        shape.on('pm:dragend', read);
      }
    }
    const marker =
      errorAt === null
        ? null
        : L.circleMarker([errorAt.lat, errorAt.lng], {
            radius: 9,
            color: p.error,
            weight: 3,
            fillColor: p.error,
            fillOpacity: 0.35,
          })
            .bindTooltip('The ring crosses itself here', { permanent: true, direction: 'top' })
            .addTo(instance);
    return () => {
      if (map.current !== instance) return; // the map is gone, and its layers with it
      if (shape !== null) {
        if (shape.pm.enabled()) shape.pm.disable();
        shape.remove();
      }
      marker?.remove();
    };
  }, [ring, circle, errorAt, tool, themeTick]);

  // --- draw tools ---------------------------------------------------------
  useEffect(() => {
    const instance = map.current;
    if (instance === null) return undefined;
    const p = palette();
    const pathOptions = { color: p.accent, fillColor: p.accent, fillOpacity: 0.15, weight: 2.5 };
    if (tool === 'polygon') {
      instance.pm.enableDraw('Polygon', {
        snappable: false,
        pathOptions,
        templineStyle: pathOptions,
        hintlineStyle: { ...pathOptions, dashArray: [5, 5] },
      });
    } else if (tool === 'circle') {
      instance.pm.enableDraw('Circle', {
        snappable: false,
        pathOptions,
        templineStyle: pathOptions,
        hintlineStyle: { ...pathOptions, dashArray: [5, 5] },
      });
    }
    return () => {
      if (map.current === instance) instance.pm.disableDraw();
    };
  }, [tool]);

  // --- keep the shape in view -------------------------------------------------
  // Whenever the shape is not wholly in view -- drawn, loaded, or *typed* somewhere else --
  // the map moves to it. Keyed only on "a new shape" before, so a circle whose centre was typed
  // elsewhere was redrawn off-screen and looked as if it had vanished (owner report, E57).
  // A shape edited in view does not move the map.
  useEffect(() => {
    const instance = map.current;
    if (instance === null) return;
    let bounds: L.LatLngBounds | null = null;
    if (ring !== null && ring.length >= 3) {
      bounds = L.latLngBounds(ring.map(([lat, lng]) => L.latLng(lat, lng)));
    } else if (circle !== null) {
      bounds = L.latLng(circle.lat, circle.lng).toBounds(circle.radius_m * 2);
    }
    if (bounds === null || !bounds.isValid()) return;
    // In view and big enough to see: leave the map alone. A speck (a 2 km circle at country
    // zoom) is zoomed to, as is anything out of view.
    const ne = instance.latLngToContainerPoint(bounds.getNorthEast());
    const sw = instance.latLngToContainerPoint(bounds.getSouthWest());
    const speck = Math.max(Math.abs(ne.x - sw.x), Math.abs(ne.y - sw.y)) < MIN_SHAPE_PX;
    if (instance.getBounds().contains(bounds) && !speck) return;
    instance.fitBounds(bounds, { padding: [40, 40], maxZoom: MAX_ZOOM, animate: false });
  }, [ring, circle]);

  return (
    <div className="geofence-map-wrap">
      <div
        ref={element}
        className="map geofence-map"
        role="application"
        aria-label="Geofence map. Use the tool rail to pick regions or draw a shape; coordinates can also be typed in the inspector."
      />
      {loadError !== null && (
        <Alert tone="warn" title="The outlines did not load">
          Regions can still be chosen from the list in the inspector. ({loadError})
        </Alert>
      )}
    </div>
  );
}
