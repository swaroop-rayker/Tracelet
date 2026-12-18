/**
 * Fetches and decodes boundary tiers off the main thread (ADR-0041). Parsing the world tier
 * and decoding its TopoJSON took 121 ms on a 4x-throttled CPU: one long task while the page
 * was starting. Here it costs the main thread only the hand-over of the decoded features.
 *
 * Messages in: `{ id, url, objects }` to load, `{ abort: id }` to cancel.
 * Messages out: `{ id, ok: true, objects, chunks }` or `{ id, ok: false, error }`.
 */

import { decodeTopology, type Decoded } from './decode';

interface Load {
  readonly id: number;
  readonly url: string;
  readonly objects: readonly string[];
}
interface Abort {
  readonly abort: number;
}
type Reply =
  | ({ readonly id: number; readonly ok: true } & Decoded)
  | { readonly id: number; readonly ok: false; readonly error: string };

/** The parts of a dedicated worker's scope used here (the DOM lib types `self` as a window). */
const scope = self as unknown as {
  onmessage: ((event: MessageEvent<Load | Abort>) => void) | null;
  postMessage: (message: Reply) => void;
};

const running = new Map<number, AbortController>();

scope.onmessage = (event) => {
  const message = event.data;
  if ('abort' in message) {
    running.get(message.abort)?.abort();
    running.delete(message.abort);
    return;
  }
  const controller = new AbortController();
  running.set(message.id, controller);
  void (async () => {
    try {
      const response = await fetch(message.url, { signal: controller.signal });
      if (!response.ok) throw new Error(`${message.url}: ${String(response.status)}`);
      const body: unknown = await response.json();
      scope.postMessage({ id: message.id, ok: true, ...decodeTopology(body, message.objects) });
    } catch (error) {
      scope.postMessage({
        id: message.id,
        ok: false,
        error: error instanceof Error ? error.message : 'unknown',
      });
    } finally {
      running.delete(message.id);
    }
  })();
};
