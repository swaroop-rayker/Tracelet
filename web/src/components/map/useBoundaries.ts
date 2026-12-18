/**
 * Which boundary tiers a map draws (ADR-0041), for the visit map and the geofence editor.
 *
 * The world tier loads first. Whenever the view or the map's own needs change, `want` names
 * the countries to draw from their own tier; the new set replaces the old one only once every
 * file has arrived, so a swap never shows a blank or half-drawn map, and a failed load keeps
 * what is drawn. Requests the view has moved past are cancelled.
 */

import { useEffect, useRef, useState } from 'react';
import type L from 'leaflet';
import {
  chunksIn,
  CLOSE_FROM,
  hasCountryTier,
  LOW_TO,
  TierLoader,
  type CloseChunk,
  type CountryTier,
  type WorldTier,
} from './boundaries';

export interface View {
  readonly zoom: number;
  /** `[west, south, east, north]`, longitudes possibly past ±180°. */
  readonly box: readonly [number, number, number, number];
}

export interface Boundaries {
  readonly world: WorldTier | null;
  readonly tiers: ReadonlyMap<string, CountryTier>;
  /**
   * From zoom 8, with `close`: the close tier's pieces (`owner/id`) of the countries in `tiers`
   * around the view; null below zoom 8, and until every piece a new set of countries needs
   * has arrived, so a view never mixes the close tier with a country's own.
   */
  readonly close: ReadonlyMap<string, CloseChunk> | null;
  readonly error: boolean;
}

function viewOf(map: L.Map): View {
  const b = map.getBounds();
  return { zoom: map.getZoom(), box: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()] };
}

const NONE: ReadonlyMap<string, CountryTier> = new Map();

/**
 * @param map    the map, once made
 * @param want   the countries to draw from their own tier for a view
 * @param wantKey changes whenever `want` would answer differently for the same view
 */
export function useBoundaries(
  map: L.Map | null,
  want: (view: View) => readonly string[],
  wantKey: string,
  withClose = false,
  /** Whether the full world tier is drawn at all (the editor with a country open draws it alone). */
  withWorld = true,
): Boundaries {
  const loader = useRef<TierLoader | null>(null);
  // The light world tier first (the editor opens at zoom 2); the full one from zoom 3.
  const [low, setLow] = useState<WorldTier | null>(null);
  const [full, setFull] = useState<WorldTier | null>(null);
  const [tiers, setTiers] = useState<ReadonlyMap<string, CountryTier>>(NONE);
  const [error, setError] = useState(false);
  const [view, setView] = useState<View | null>(null);
  const wantRef = useRef(want);
  useEffect(() => {
    wantRef.current = want;
  }, [want]);

  useEffect(() => {
    const own = new TierLoader();
    loader.current = own;
    let live = true;
    own
      .world('low')
      .then((w) => {
        if (live) setLow(w);
      })
      .catch(() => {
        if (live) setError(true);
      });
    return () => {
      live = false;
      own.dispose();
    };
  }, []);

  useEffect(() => {
    if (map === null) return undefined;
    const moved = (): void => {
      setView(viewOf(map));
    };
    moved();
    map.on('moveend', moved);
    return () => {
      map.off('moveend', moved);
    };
  }, [map]);

  const fullAsked = useRef(false);
  useEffect(() => {
    const own = loader.current;
    if (own === null || view === null || view.zoom <= LOW_TO || fullAsked.current || !withWorld)
      return;
    fullAsked.current = true;
    own
      .world('world')
      .then(setFull)
      .catch(() => {
        fullAsked.current = false;
      });
  }, [view, withWorld]);
  const world = view !== null && view.zoom > LOW_TO ? (full ?? low) : (low ?? full);

  const request = useRef(0);
  useEffect(() => {
    const own = loader.current;
    if (own === null || view === null) return;
    const codes = [...new Set(wantRef.current(view))].filter(hasCountryTier).sort();
    const current = [...tiers.keys()].sort();
    if (codes.join() === current.join()) return;
    const ticket = (request.current += 1);
    own
      .countries(codes)
      .then((next) => {
        if (ticket === request.current) setTiers(next);
      })
      .catch(() => {
        // Superseded (cancelled) or failed: what is drawn stays drawn.
      });
  }, [view, wantKey, tiers]);

  const [close, setClose] = useState<ReadonlyMap<string, CloseChunk> | null>(null);
  const closeFor = useRef<ReadonlyMap<string, CountryTier> | null>(null);
  const closeRequest = useRef(0);
  useEffect(() => {
    const own = loader.current;
    if (own === null || view === null) return;
    if (!withClose || view.zoom < CLOSE_FROM) {
      closeRequest.current += 1;
      closeFor.current = null;
      if (close !== null) setClose(null);
      return;
    }
    const keys = [...tiers.values()]
      .flatMap((t) => chunksIn(t, view.box).map((id) => `${t.code}/${id}`))
      .sort();
    if (keys.length === 0) {
      if (close !== null) setClose(null);
      return;
    }
    const sameCountries = closeFor.current === tiers;
    if (sameCountries && close !== null && keys.every((k) => close.has(k))) return;
    // New countries: draw their own tiers until their close pieces have all arrived (the
    // effect runs again once `close` is cleared, and asks then).
    if (!sameCountries && close !== null) {
      setClose(null);
      return;
    }
    const ticket = (closeRequest.current += 1);
    own
      .close(keys)
      .then((next) => {
        if (ticket !== closeRequest.current) return;
        closeFor.current = tiers;
        setClose(next);
      })
      .catch(() => {
        // Superseded or failed: the country tier stays.
      });
  }, [view, tiers, withClose, close]);

  return { world, tiers, close, error };
}
