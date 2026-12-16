# ADR-0034 — Capture handoff v2: an awaited `POST /r`, a no-script marker, and server-side fallback hints

**Status:** Accepted (2026-12-15). Requested by the repository owner ("fix empty
`visit.client.*` fields and aborted client requests on `go.soliton.in`, especially in
Instagram's in-app browser").
**Deciders:** repository owner
**Amends:** ADR-0004 (server-authoritative capture), SPEC F2.AC4, F2.AC5, F3.AC5, F3.AC6
(SPEC §11 row 42); `capture/templates/capture.html`
**Relates to:** ADR-0028 (bounded redirect), ADR-0032 (nonce on mobile networks), ADR-0033
(the link host serves `/r*` only), F2.AC6, F2.AC11, F2.AC12, F5, CLAUDE.md invariants 1, 2, 7

---

## Context

The capture page is already server-rendered, `200 text/html`, with its script inlined under
a per-response CSP nonce and no external asset (F2.AC1-AC4). Three things still go wrong for
in-app browsers, measured on production visits:

1. **The send is not awaited.** The page fires `fetch(..., {keepalive: true})` about 150 ms
   before its timer calls `location.replace()`. Chromium keeps a keepalive request alive
   across the navigation; **iOS WKWebView (Instagram, Facebook) cancels it**. The visit then
   waits for the sweeper and is finalised `server_only` with every `client.*` field null.
2. **A `server_only` visit shows nothing about the device** although the request said a great
   deal: Instagram's user agent carries the hardware model, OS version, locale, screen scale
   and resolution (`... Instagram 337.0.3.23.54 (iPhone15,3; iOS 17_5_1; en_IN; en;
   scale=3.00; 1290x2796; ...)`), Facebook's carries `FBDV`, `FBSV`, `FBSS` and `FBLC`,
   `Accept-Language` the languages, and behind Cloudflare `cf-timezone` the zone.
3. **The link host serves `/r*` only** (ADR-0033), so the enrichment POST at `/api/v1/s/{nonce}`
   and the honeypot at `/api/v1/hp/{token}` would be `404` there.

## Decision

1. **The page hands off to `POST /r`**, the token in the JSON body (`"token"`), with
   `fetch('/r', {method: 'POST', keepalive: true, credentials: 'omit', headers:
   {'Content-Type': 'application/json'}, body})`. Only if `fetch` throws or rejects does it fall
   back to `navigator.sendBeacon('/r', <the same JSON as a Blob>)`. The answer is `204`, as
   before. The honeypot link moves to `/r/h/{token}`. The old paths stay as aliases for pages
   served just before a deploy.
2. **The page awaits the send, at most 400 ms**: `Promise.race([post, sleep(400)])`, then
   `location.replace(destination)`. It sends as soon as its signals are ready -- usually a few
   milliseconds, because the geolocation permission query answers at once -- and no later
   than 400 ms before the link's hard timer. So a typical visitor now leaves **sooner** than
   before (POST round trip, ~300 ms behind Cloudflare, instead of the full 700 ms timer),
   and the worst case is unchanged: **the hard timer at `interstitial_ms` still fires
   whatever the network does** (F2.AC5, invariant 1). "Continue now", and "Continue without
   sharing" on a link that asks, use the same send-then-race before leaving; with no script
   they are plain links, as before.
3. **No script at all: a marker.** The page carries `<noscript><img src="/r?id=<token>&js=0"
   width="1" height="1" alt=""></noscript>` beside the existing `<noscript>` meta refresh. A
   browser that runs no script loads it before the refresh (a refresh waits for the document's
   load). `GET /r` with `id` and `js` is the marker, never a capture: the token is verified
   (MAC and prefix, as the honeypot's), the visit -- if still awaiting enrichment -- is
   finalised at once as `server_only` with `capture_mode='js_blocked'`, and the answer is
   always the same 1x1 GIF, `no-store`. The token stands in for the visit id: a bare id would
   let anyone flag anyone's visit. The capture page's CSP gains `img-src 'self'` for it.
4. **Server-side fallback hints**, computed at capture from the request alone and stored in a
   new `visits.server_hints` (JSONB), every value with its source:
   - Instagram, Facebook and Messenger in-app-browser tokens: hardware model and name, OS and
     version, app and version, locale, screen scale and resolution (physical pixels, and CSS
     pixels derived with the scale);
   - Android user agents that still carry a model (WebViews): the model;
   - a curated table of iPhone model identifiers (`iPhone15,3` -> iPhone 14 Pro Max,
     430x932 @3) when a token names the model but not the screen;
   - `Accept-Language`: the languages, in quality order;
   - Client Hints (`Sec-CH-UA`, `-Mobile`, `-Platform`, `-Model`): brands, platform, mobile,
     model. Capture responses send `Accept-CH: Sec-CH-UA, Sec-CH-UA-Mobile, Sec-CH-UA-Platform,
     Sec-CH-UA-Model`, so a Chromium browser sends the model on the `POST /r` that follows;
     those headers are merged into the hints then. No `Critical-CH`: it makes the browser
     repeat the request, which would be a second capture;
   - from a **verified** Cloudflare edge only (F13.AC6): `cf-timezone`, `cf-ipcity`,
     `cf-region`, `cf-region-code`. **Never `cf-iplatitude` or `cf-iplongitude`**: F4.AC3
     stores no coordinates without consent, and a log or a row must not hold what the other
     refuses.
5. **`visits.capture_mode`** records how the visit was enriched: `client_js` (the page's own
   report arrived), `server_fallback` (the sweeper finalised it; only server facts and hints),
   or `js_blocked` (the marker). `NULL` while pending and on rate-limited rows.
6. **Hints are shown, never believed as client facts.** The client columns (`screen_w`,
   `dpr`, `tz_iana`, `languages`, ...) stay exactly what the page reported; a later client
   report is never overwritten by a hint and a hint never fills a client column. The
   dashboard and the API show the effective value -- the client's if there is one, else the
   hint's -- **with its source**. The classifier and the inference engine read only client
   columns, as before: a user agent is the cheapest thing a bot can fake, so a hint-filled
   "screen" must never count as evidence of a person (ADR-0011), and a Cloudflare timezone
   must never cross-check a location derived from the same address (S11, F4.AC9).

## Alternatives considered

| Option | Why rejected |
|---|---|
| Keep the 150 ms fire-and-forget | Is the WKWebView loss |
| Await the POST without a cap | Puts the visitor's journey behind the network (invariant 1) |
| Raise every link's timer | Slower for everyone, still lost when the POST is slower than the timer |
| `sendBeacon` first | No response to await, so no way to know the request left before navigating; some webviews drop it too |
| Write hints into the client columns | A spoofed Instagram user agent would become a "screen", the classifier's evidence of a person; and `F3.AC5` keeps an absent client value `NULL` with its reason |
| `GET /r?id=<visit id>&js=0` with the raw id | Anyone holding an id could mark any visit; the signed token costs nothing |
| `Critical-CH` to get the model on the first request | The browser retries the whole navigation: two captures per visitor |
| Store `cf-iplatitude`/`cf-iplongitude` | Coordinates without consent (F4.AC3, OOS4) |
| A user-agent parsing library (`ua-parser`, `device-detector`) | Large rule sets in every worker for three app families; ADR-0011's reasoning holds |

## Consequences

**Positive:** in-app-browser visits keep their client report far more often; every
`server_only` visit from Instagram or Facebook still shows a device, a screen, a scale, a
locale and (behind Cloudflare) a timezone, each labelled with where it came from; script-less
visits are finalised and alerted at once instead of after 90 s; most visitors reach the
destination sooner.

**Negative, accepted:**
- One more JSONB column on `visits` (~200-400 bytes a row).
- The bare capture path has a second meaning with `id` and `js` -- a share URL never carries
  them; documented in API.md.
- A visit's displayed screen may come from a user agent. The source is always shown, and
  analytics breakdowns (F9.AC4) keep counting client values only.
