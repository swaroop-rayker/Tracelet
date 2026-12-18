/**
 * TopoJSON to GeoJSON features, for the boundary tiers (ADR-0041). Shared by the decode worker
 * and the main thread, which decodes in place only where a worker cannot start.
 */

import { feature } from 'topojson-client';
import type { GeometryCollection, Topology } from 'topojson-specification';

export interface Decoded {
  /** Each named object's features. */
  readonly objects: Readonly<Record<string, readonly GeoJSON.Feature[]>>;
  /** A country file's close-tier index (empty for other files). */
  readonly chunks: readonly unknown[];
}

function isTopology(value: unknown): value is Topology {
  return (
    typeof value === 'object' &&
    value !== null &&
    (value as { type?: unknown }).type === 'Topology' &&
    typeof (value as { objects?: unknown }).objects === 'object'
  );
}

export function decodeTopology(body: unknown, names: readonly string[]): Decoded {
  if (!isTopology(body)) throw new Error('malformed boundary file');
  const objects: Record<string, readonly GeoJSON.Feature[]> = {};
  for (const name of names) {
    const object = body.objects[name] as GeometryCollection | undefined;
    objects[name] =
      object === undefined
        ? []
        : (feature(body, object) as unknown as { readonly features: GeoJSON.Feature[] }).features;
  }
  const chunks = (body as unknown as { readonly chunks?: unknown }).chunks;
  return { objects, chunks: Array.isArray(chunks) ? (chunks as unknown[]) : [] };
}
