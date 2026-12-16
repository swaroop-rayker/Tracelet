/** Shared reading of a visit summary. */

import type { VisitSummary } from '@/api/schemas';
import { countryName, pct } from '@/format';

export interface Place {
  /** City, state, country: the deepest the engine could place the visit. */
  readonly text: string;
  /** Confidence at the deepest level shown, 0..1, or null when nothing was placed. */
  readonly confidence: number | null;
  /** True when the engine *stated* the deepest level shown (strict), not only guessed it. */
  readonly confirmed: boolean;
}

const SHOWN = [
  ['city', 'city'],
  ['admin1', 'admin1'],
  ['country_code', 'country'],
] as const;

export const PROCESSING = 'Processing…';

/**
 * Recorded but not yet located and classified: the inference job runs every few seconds,
 * and a visit whose page never reported back waits for the sweeper first (about 90 s).
 * Shown as "Processing…", never as "Location unknown" or "Unknown network", which would
 * read as a finding (M9). A rate-limited visit is never inferred, so it is never pending.
 */
export function isProcessing(visit: VisitSummary): boolean {
  return visit.inferred_at === null && visit.stage !== 'rate_limited';
}

/**
 * Where a visit was, as text: the best guess at every level -- the highest-confidence
 * value the engine found (ADR-0018). It always agrees with strict wherever strict emitted,
 * so a confirmed level reads the same either way; an unconfirmed one carries its confidence.
 */
export function placeOf(visit: VisitSummary): Place {
  if (isProcessing(visit)) return { text: PROCESSING, confidence: null, confirmed: false };
  const { strict, advisory, confidence } = visit.location;
  // Advisory first; strict only as a fallback for a visit inferred before advisory was
  // always populated.
  const source = SHOWN.some(([key]) => advisory[key]) ? advisory : strict;
  const parts: string[] = [];
  let deepest: (typeof SHOWN)[number] | null = null;
  for (const entry of SHOWN) {
    const value = source[entry[0]];
    if (value === null || value === undefined || value === '') continue;
    parts.push(entry[0] === 'country_code' ? countryName(value) : value);
    deepest ??= entry;
  }
  if (deepest === null) return { text: 'Location unknown', confidence: null, confirmed: false };
  const [key, level] = deepest;
  return {
    text: parts.join(', '),
    confidence: confidence[level] ?? null,
    confirmed: Boolean(strict[key]),
  };
}

/** "Hyderabad, Telangana, India · 55%" -- the confidence only when it is a guess. */
export function placeLabel(place: Place): string {
  return place.confirmed || place.confidence === null
    ? place.text
    : `${place.text} · ${pct(place.confidence)}`;
}

/** The heading for a visit: "Visit at 09:58, 2 Oct". */
export function visitTitle(iso: string, zone: string): string {
  const date = new Date(iso);
  const time = date.toLocaleTimeString('en-IN', {
    timeZone: zone,
    hour: '2-digit',
    minute: '2-digit',
  });
  const day = date.toLocaleDateString('en-IN', { timeZone: zone, day: 'numeric', month: 'short' });
  return `Visit at ${time}, ${day}`;
}

// ---------------------------------------------------------------------------
// ADR-0034: where a shown device value came from, and how the visit was enriched
// ---------------------------------------------------------------------------

const SOURCES: Readonly<Record<string, string>> = {
  client: 'reported by the page',
  'ua.instagram': "from Instagram's user agent",
  'ua.facebook': "from Facebook's user agent",
  'ua.messenger': "from Messenger's user agent",
  'ua.android': 'from the user agent',
  'ua.model_table': 'from the device model',
  'client-hints': 'from Client Hints',
  'accept-language': 'from Accept-Language',
  'cf-timezone': 'from Cloudflare',
  'cf-location': 'from Cloudflare',
};

export function sourceLabel(source: string | null): string {
  if (source === null) return '';
  return SOURCES[source] ?? source;
}

const CAPTURE_MODES: Readonly<Record<string, string>> = {
  client_js: 'The page reported back',
  server_fallback: 'Server only: the page never reported back',
  js_blocked: 'No script ran in this browser',
};

export function captureModeLabel(mode: string | null): string {
  return mode === null ? 'Waiting for the page' : (CAPTURE_MODES[mode] ?? mode);
}

// ---------------------------------------------------------------------------
// ADR-0037: what makes an automated visit automated
// ---------------------------------------------------------------------------

const AUTOMATION_KIND: Readonly<Record<string, string>> = {
  ai_agent: 'AI agent',
  crawler: 'Crawler or link preview',
  hosting: 'Hosting network',
  tor: 'Tor exit',
  bot: 'Bot',
  spam: 'Malicious automation',
  spoofed: 'Contradicting claims',
};

export function automationText(visit: VisitSummary): string {
  const automation = visit.automation;
  if (automation === null) return '—';
  const kind = AUTOMATION_KIND[automation.kind] ?? automation.kind.replace(/_/g, ' ');
  return automation.name === null ? kind : `${kind} · ${automation.name}`;
}
