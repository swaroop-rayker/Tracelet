/**
 * The visit map (F9.AC5): a choropleth by country or by state/province, worldwide, and
 * clustered points. Shared by the Geography page and the Overview card (DESIGN 12 E17), and
 * always loaded lazily by the latter, so Leaflet stays out of the Overview chunk (UI-24).
 *
 * **Best-guess location** (ADR-0018): each visit is shaded and plotted where the engine
 * thinks it most likely was. Visits no source could place in a country are counted beside the
 * map, never drawn somewhere convenient.
 *
 * Boundaries are Natural Earth (public domain), countries in the India point-of-view variant,
 * built by scripts/build-boundaries.mjs. First-order divisions ship as one file per country,
 * **named exactly as the inference engine names them** (GeoNames), and only the files for
 * countries whose visits have a state are fetched. A state with visits but no drawable
 * boundary is named under the map, not dropped.
 *
 * **There are no map tiles** (ADR-0017): the map is drawn from the shipped outlines alone and
 * makes no request to a third party. Zoom stops where the outlines (about 1 km) stop being
 * faithful.
 *
 * Colour is never the only signal (NFR7.AC3): every shaded area has a text tooltip and the
 * legend states its ranges in numbers. The map is keyboard-pannable (Leaflet's own handling).
 *
 * **It opens on the data** (DESIGN 6.6, ERRORS E109): fitted to the shaded areas and the points,
 * or to India when there are none, once the container has a size -- and again whenever the
 * container is resized, until the person has moved the map. The wheel scrolls the page; it
 * zooms the map only once the map has focus (a click or Tab), so scrolling past the map no
 * longer zooms it out to an empty ocean.
 */

import 'leaflet/dist/leaflet.css';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import L from 'leaflet';
import type { Geo } from '@/api/schemas';
import { escapeHtml } from '@/components/chartkit';
import { Alert, Legend, type Swatch } from '@/components/ui';
import { count, countryName } from '@/format';
import { palette, type Palette } from '@/theme';
import {
  COUNTRY_FROM,
  countriesIn,
  countryDraws,
  prefetchWorld,
  worldDraws,
  type CountryFeature,
  type LineProps,
} from './boundaries';
import { areaLayer, canvasFor, lineLayer, outlineLayer } from './crisp';
import { fitBox, fitKey, INDIA, mainBox, type Box } from './fit';
import { sharedWeight } from './ink';
import { nearestLng } from './worlds';
import { useBoundaries, type View } from './useBoundaries';

export type Layer = 'countries' | 'admin1';

// The visit map opens zoomed in: both world tiers, fetched while the page waits for its data.
prefetchWorld(['low', 'world']);

/** Five classes by count, so the legend can state each range as numbers. */
function classes(values: readonly number[]): number[] {
  const max = Math.max(0, ...values);
  if (max <= 5) return [1, 2, 3, 4, 5].map((n) => Math.min(n, Math.max(max, 1)));
  return [0.2, 0.4, 0.6, 0.8, 1].map((f) => Math.ceil(max * f));
}

const POINTS_PANE = 'visit-points';
/** Coasts and borders, each drawn once, over the areas (which have no stroke). */
const LINES_PANE = 'visit-lines';
/** Hover and selection outlines, over the lines and under the points. */
const HIGHLIGHT_PANE = 'visit-highlight';

type Areas = GeoJSON.Polygon | GeoJSON.MultiPolygon;

/** How a fit is applied: never zoomed past the outlines' faithful range, never animated. */
const FIT: L.FitBoundsOptions = { maxZoom: 6, padding: [16, 16], animate: false };

/**
 * Fit the map to a box, if its container has a size yet. A fit into a container Leaflet
 * measured as empty is computed from a negative size and lands nowhere useful, so an unsized
 * map waits for the resize observer instead (ERRORS E109).
 *
 * Not animated: the first load draws twice in quick succession, and Leaflet silently drops a
 * view change made while a zoom animation is still running.
 */
function fit(instance: L.Map, box: Box): void {
  const size = instance.getSize();
  if (size.x < 64 || size.y < 64) return;
  instance.fitBounds(L.latLngBounds([box[0][0], box[0][1]], [box[1][0], box[1][1]]), FIT);
}

function stateKey(country: string, name: string): string {
  return `${country}|${name}`;
}

export type AreaKind = 'country' | 'admin1';

export default function VisitMap({
  data,
  layer,
  showPoints = true,
  compact = false,
  onArea,
}: {
  readonly data: Geo;
  readonly layer: Layer;
  /** Clustered points over the shading; off on the Overview card, which shades only. */
  readonly showPoints?: boolean;
  /** The card height instead of the page height. */
  readonly compact?: boolean;
  /** Called with `country` and `IN`, or `admin1` and `IN|Karnataka`, when an area is clicked. */
  readonly onArea?: ((kind: AreaKind, key: string) => void) | undefined;
}): React.JSX.Element {
  const element = useRef<HTMLDivElement | null>(null);
  const map = useRef<L.Map | null>(null);
  const [instance, setInstance] = useState<L.Map | null>(null);
  // The selected area's key, kept across redraws (a new tier, a new theme).
  const selectedKey = useRef<string | null>(null);
  // The view the map should show, what it was fitted for, and whether the person has since
  // moved it (then a resize keeps their view rather than refitting).
  const target = useRef<Box>(INDIA);
  const fittedFor = useRef<string | null>(null);
  const touched = useRef(false);
  const [themeTick, setThemeTick] = useState(0);
  const [undrawn, setUndrawn] = useState<readonly string[]>([]);
  // Read through a ref, so a new callback each render does not redraw the map.
  const onAreaRef = useRef(onArea);
  useEffect(() => {
    onAreaRef.current = onArea;
  }, [onArea]);

  const counts = useMemo(() => {
    if (layer === 'countries') return new Map(data.countries.map((c) => [c.country_code, c.count]));
    return new Map(data.admin1.map((a) => [stateKey(a.country_code, a.admin1), a.count]));
  }, [data, layer]);
  const steps = useMemo(() => classes([...counts.values()]), [counts]);

  // Countries whose divisions are shaded need their own tier at every zoom; from zoom 5 every
  // country in view is drawn from its own tier too (ADR-0041).
  const divisionCountries = useMemo(
    () => (layer === 'admin1' ? [...new Set(data.admin1.map((a) => a.country_code))].sort() : []),
    [data, layer],
  );
  const want = useCallback(
    (view: View) => [
      ...divisionCountries,
      ...(view.zoom >= COUNTRY_FROM ? countriesIn(view.box) : []),
    ],
    [divisionCountries],
  );
  const { world, tiers, error } = useBoundaries(instance, want, divisionCountries.join());
  const boundaryError = error
    ? 'Boundaries could not be loaded; the tables below have every figure.'
    : null;

  useEffect(() => {
    const container = element.current;
    if (container === null) return undefined;
    const instance = L.map(container, {
      minZoom: 1,
      // The outlines are simplified to roughly 1 km; past this they stop being faithful.
      maxZoom: 7,
      worldCopyJump: true,
      keyboard: true,
      // The wheel scrolls the page past the map; it zooms only while the map has focus.
      scrollWheelZoom: false,
    });
    instance.on('focus', () => {
      instance.scrollWheelZoom.enable();
    });
    instance.on('blur', () => {
      instance.scrollWheelZoom.disable();
    });
    // A view is needed before any layer is added; the real fit follows once there is data.
    instance.setView([22, 80], 4, { animate: false });
    fit(instance, target.current);
    // Leaflet measures its container once and follows only window resizes, not a sidebar
    // collapsing or a container that had no size yet when the map was made (ERRORS E109).
    const resized = new ResizeObserver(() => {
      instance.invalidateSize({ pan: false });
      if (!touched.current) fit(instance, target.current);
    });
    resized.observe(container);
    const touch = (): void => {
      touched.current = true;
    };
    for (const name of ['pointerdown', 'wheel', 'keydown'] as const) {
      container.addEventListener(name, touch, { passive: true });
    }
    instance.attributionControl.setPrefix(false);
    instance.attributionControl.addAttribution(
      'Boundaries: <a href="https://www.naturalearthdata.com/">Natural Earth</a> · Names: <a href="https://www.geonames.org/">GeoNames</a>',
    );
    // Points live in their own pane above the shapes, so an area brought to the front
    // by a hover or a click never covers them.
    instance.createPane(POINTS_PANE).style.zIndex = '450';
    instance.createPane(LINES_PANE).style.zIndex = '410';
    instance.createPane(HIGHLIGHT_PANE).style.zIndex = '420';
    map.current = instance;
    setInstance(instance);
    const onTheme = (): void => {
      setThemeTick((n) => n + 1);
    };
    window.addEventListener('tracelet:theme', onTheme);
    return () => {
      window.removeEventListener('tracelet:theme', onTheme);
      resized.disconnect();
      for (const name of ['pointerdown', 'wheel', 'keydown'] as const) {
        container.removeEventListener(name, touch);
      }
      instance.remove();
      map.current = null;
      setInstance(null);
    };
  }, []);

  useEffect(() => {
    const instance = map.current;
    if (instance === null || world === null) return undefined;
    const p = palette();
    const group = L.layerGroup().addTo(instance);
    const highlights = L.layerGroup().addTo(instance);
    const tiered = new Set(tiers.keys());
    const shaded = new Set(divisionCountries);

    // Hover brightens an area's border; a click selects it with a bold outline that stays
    // until the map background is clicked or Escape is pressed. Both are outlines drawn over
    // the boundary lines, from the area's own geometry.
    const fillPane = canvasFor(instance, 'overlayPane');
    const linePane = canvasFor(instance, LINES_PANE);
    const hoverStyle: L.PolylineOptions = {
      color: p.text,
      weight: 1.5,
      opacity: 1,
      pane: HIGHLIGHT_PANE,
      renderer: canvasFor(instance, HIGHLIGHT_PANE),
    };
    const chosenStyle: L.PolylineOptions = {
      color: p.text,
      weight: 3,
      opacity: 1,
      pane: HIGHLIGHT_PANE,
      renderer: canvasFor(instance, HIGHLIGHT_PANE),
    };
    let selected: { readonly key: string; readonly outline: L.Layer } | null = null;
    let hovered: L.Layer | null = null;
    const unhover = (): void => {
      if (hovered !== null) highlights.removeLayer(hovered);
      hovered = null;
    };
    const clear = (): void => {
      if (selected !== null) highlights.removeLayer(selected.outline);
      selected = null;
      selectedKey.current = null;
    };
    const select = (key: string, geometry: Areas): void => {
      clear();
      unhover();
      selected = { key, outline: outlineLayer(geometry, chosenStyle).addTo(highlights) };
      selectedKey.current = key;
    };
    const geometryByKey = new Map<string, Areas>();
    const highlightable = (shape: L.Polygon, key: string, geometry: Areas): void => {
      geometryByKey.set(key, geometry);
      shape.on('mouseover', () => {
        if (selected?.key === key) return;
        unhover();
        hovered = outlineLayer(geometry, hoverStyle).addTo(highlights);
      });
      shape.on('mouseout', unhover);
      shape.on('click', (event: L.LeafletMouseEvent) => {
        L.DomEvent.stopPropagation(event);
        if (selected?.key === key) return;
        select(key, geometry);
      });
    };
    const onKey = (event: L.LeafletKeyboardEvent): void => {
      if (event.originalEvent.key === 'Escape') clear();
    };
    // With `onArea`, a click on a shaded area also applies it as a filter (DESIGN 12 E17).
    const pickable = (shape: L.Layer, kind: AreaKind, key: string): void => {
      shape.on('click', () => {
        onAreaRef.current?.(kind, key);
      });
    };
    instance.on('click', clear);
    instance.on('keydown', onKey);

    // What the view is fitted to: each shaded area's main polygon, keyed for `fitKey`.
    const areas = new Map<string, Box>();
    const placed = (key: string, geometry: GeoJSON.Geometry | null): void => {
      const box = mainBox(geometry);
      if (box !== null) areas.set(key, box);
    };

    // Areas have no stroke: the lines below draw each coast and border once.
    const area = (geometry: Areas, style: L.PathOptions, interactive: boolean): L.Polygon =>
      areaLayer(geometry, { ...style, renderer: fillPane, stroke: false, interactive }).addTo(
        group,
      );
    const countryFeatures: CountryFeature[] = [
      ...world.countries.filter((f) => !tiered.has(f.properties.code)),
      ...[...tiers.values()].flatMap((t) => t.country),
    ];

    if (layer === 'countries') {
      for (const f of countryFeatures) {
        const { code } = f.properties;
        const n = counts.get(code) ?? 0;
        const shape = area(f.geometry, shade(n, steps, p), true);
        shape.bindTooltip(tip(countryName(code), n), { sticky: true });
        highlightable(shape, code, f.geometry);
        pickable(shape, 'country', code);
        if (n > 0) placed(code, f.geometry);
      }
      setUndrawn([]);
    } else {
      // Land first, so countries without divisions on the map still read as land.
      for (const f of countryFeatures) {
        area(f.geometry, shade(0, steps, p), false);
      }
      const drawn = new Set<string>();
      for (const t of tiers.values()) {
        if (!shaded.has(t.code)) continue;
        for (const f of t.states) {
          const key = stateKey(f.properties.country, f.properties.name);
          const n = counts.get(key) ?? 0;
          if (n > 0) drawn.add(key);
          const shape = area(f.geometry, shade(n, steps, p), true);
          shape.bindTooltip(tip(`${f.properties.name}, ${countryName(f.properties.country)}`, n), {
            sticky: true,
          });
          highlightable(shape, key, f.geometry);
          if (n > 0) {
            pickable(shape, 'admin1', key);
            placed(key, f.geometry);
          }
        }
      }
      // No division drawn (none has an outline): fit to the visited countries instead.
      if (areas.size === 0) {
        const visited = new Set(data.countries.map((c) => c.country_code));
        for (const f of countryFeatures) {
          if (visited.has(f.properties.code)) placed(f.properties.code, f.geometry);
        }
      }
      setUndrawn(
        data.admin1
          .filter((a) => !drawn.has(stateKey(a.country_code, a.admin1)))
          .map((a) => `${a.admin1} (${a.country_code}): ${count(a.count)}`),
      );
    }

    // Coasts and borders once each: the world tier's, less those of countries drawn from their
    // own tier, then each of those tiers' (a shared border by one of the two). Division edges
    // only where divisions are shaded.
    const countryLine: L.PolylineOptions =
      layer === 'countries'
        ? { color: p.muted, weight: 0.6, opacity: 0.8, pane: LINES_PANE, renderer: linePane }
        : { color: p.muted, weight: 0.8, opacity: 1, pane: LINES_PANE, renderer: linePane };
    const stateLine: L.PolylineOptions = {
      color: p.muted,
      weight: sharedWeight(0.5, 0.8),
      opacity: 0.8,
      pane: LINES_PANE,
      renderer: linePane,
    };
    // Both neighbours stroked a border; a coast had one stroke.
    const borderLine: L.PolylineOptions = {
      ...countryLine,
      weight: layer === 'countries' ? sharedWeight(0.6, 0.8) : sharedWeight(0.8),
    };
    const outer = (k: LineProps['k']): L.PolylineOptions =>
      k === 'border' ? borderLine : countryLine;
    for (const line of world.lines) {
      if (worldDraws(line.properties, tiered))
        lineLayer(line.geometry, outer(line.properties.k)).addTo(group);
    }
    for (const t of tiers.values()) {
      for (const line of t.lines) {
        if (line.properties.k === 'state') {
          if (layer === 'admin1' && shaded.has(t.code))
            lineLayer(line.geometry, stateLine).addTo(group);
        } else if (countryDraws(t.code, line.properties, tiered)) {
          lineLayer(line.geometry, outer(line.properties.k)).addTo(group);
        }
      }
    }

    // A selection survives a redraw: a new tier, a theme.
    const keep = selectedKey.current;
    const kept = keep === null ? undefined : geometryByKey.get(keep);
    if (keep !== null && kept !== undefined) select(keep, kept);

    // Refit only when the question changed (layer, period, filters), not on a redraw for a
    // theme, a cluster size or a new tier: the person's own pan and zoom are kept then.
    const key = fitKey(layer, areas.keys());
    if (fittedFor.current !== key) {
      fittedFor.current = key;
      touched.current = false;
      target.current = fitBox(
        [...areas.values()],
        data.points.map((point) => [point.lat, point.lng] as const),
      );
      fit(instance, target.current);
    }
    const markers = (showPoints ? data.points : []).map((point) => {
      const marker = L.circleMarker([point.lat, point.lng], {
        pane: POINTS_PANE,
        radius: 4 + Math.sqrt(point.count) * 2,
        color: p.text,
        weight: 1,
        fillColor: p.series[1] ?? p.accent,
        fillOpacity: 0.8,
      })
        .bindTooltip(`${count(point.count)} visit${point.count === 1 ? '' : 's'} near here`)
        .addTo(group);
      return { marker, point };
    });
    // Each point sits on the repeat of the world nearest the view's middle (ERRORS E113).
    const placePoints = (): void => {
      const { lng: middle } = instance.getCenter();
      for (const { marker, point } of markers) {
        const lng = nearestLng(point.lng, middle);
        if (marker.getLatLng().lng !== lng) marker.setLatLng([point.lat, lng]);
      }
    };
    placePoints();
    instance.on('moveend', placePoints);

    return () => {
      instance.off('moveend', placePoints);
      instance.off('click', clear);
      instance.off('keydown', onKey);
      group.remove();
      highlights.remove();
    };
  }, [data, layer, counts, steps, themeTick, showPoints, world, tiers, divisionCountries]);

  return (
    <div className="stack">
      <div
        ref={element}
        className={compact ? 'map map--compact' : 'map'}
        role="region"
        aria-label="Map of visits by best-guess location. Use the arrow keys to pan and plus or minus to zoom."
      />
      {boundaryError !== null && <Alert tone="error" title={boundaryError} />}
      <div className="map-foot">
        <MapLegend steps={steps} />
        {(data.abstained > 0 || data.points_truncated) && (
          <span className="t-meta">
            {data.abstained > 0
              ? `${count(data.abstained)} visits are not on the map: no source could place their country.`
              : ''}
            {showPoints && data.points_truncated
              ? ' Only the 2,000 largest clusters are drawn.'
              : ''}
          </span>
        )}
      </div>
      {layer === 'admin1' && undrawn.length > 0 && (
        <Alert tone="info" title="Counted but not drawn">
          No outline matches these divisions exactly, so they are counted but not drawn:{' '}
          {undrawn.join('; ')}.
        </Alert>
      )}
    </div>
  );
}

function tip(name: string, n: number): string {
  const visits = n === 0 ? 'no visits' : `${count(n)} visit${n === 1 ? '' : 's'}`;
  return `${escapeHtml(name)}: ${visits}`;
}

function shade(n: number, steps: readonly number[], p: Palette): L.PathOptions {
  if (n === 0) return { color: p.border, weight: 0.5, fillColor: p.mapLand, fillOpacity: 1 };
  const index = steps.findIndex((s) => n <= s);
  return {
    color: p.border,
    weight: 0.6,
    fillColor: p.sequential[index === -1 ? p.sequential.length - 1 : index] ?? p.accent,
    fillOpacity: 0.9,
  };
}

function MapLegend({ steps }: { readonly steps: readonly number[] }): React.JSX.Element {
  const items = steps.flatMap((upper, i) => {
    const lower = i === 0 ? 1 : (steps[i - 1] ?? 0) + 1;
    if (lower > upper) return [];
    const swatch = `seq-${String(i + 1)}` as Swatch;
    return [{ label: lower === upper ? count(upper) : `${count(lower)}–${count(upper)}`, swatch }];
  });
  return <Legend label="Map shading, visits per area" items={items} />;
}
