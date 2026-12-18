# ARCHITECTURE — Tracelet

**Status:** approved at Gate 3, 2026-09-25.
Decisions here are recorded individually in `docs/decisions/ADR-0001` through `ADR-0042`.
This document says **what the parts are and how data moves between them**. The ADRs say
**why**. If you change anything in this file, the ADR comes first — CLAUDE.md section 2.

---

## 1. Shape of the system

One virtual machine, three containers, one database, no message broker, no separate
worker, no metrics stack. That minimalism is a deliberate consequence of a 1 GB memory
budget and a workload of 500 visits per day; each omission has a documented trigger for
revisiting it.

```
                       ┌──────────────────────────────────────────────┐
   visitor ───────────►│ Cloudflare (free)   PURCHASED-DOMAIN PATH    │
   • real browser      │ • edge TLS in BLR/BOM  → TTFB ~300ms         │
   • in-app webview    │ • CF-Ray colo → metro geo signal (S8)        │
   • crawler / bot     │ • CF-IPCountry → country voter               │
                       │ • L0 DDoS absorption, origin IP hidden       │
                       └────────────────────┬─────────────────────────┘
                                            │  HTTPS, keep-alive, ~250ms
   ═════════════ GCP e2-micro · 1 vCPU · 1 GB RAM · 2 GB swap · 30 GB ═════════════
                                            │
                       ┌────────────────────▼─────────────────────────┐
                       │ caddy                          mem_limit 64M │
                       │ • automatic TLS (Let's Encrypt), HTTP/2      │
                       │ • HSTS, nonce CSP, security headers          │
                       │ • L1: conn limits, body cap, slow-loris      │
                       │ • trusted_proxies (Cloudflare mode)          │
                       │ • serves the built SPA as static files       │
                       │ • fallback redirect pages (ADR-0029)         │
                       └───┬──────────────────────────────────────┬───┘
            /r/* /api/*    │                                      │  / (SPA)
                       ┌───▼──────────────────────────────────────┴───┐
                       │ api    gunicorn → 1 × uvicorn   mem_limit 420M│
                       │                                              │
                       │  ┌────────────────────────────────────────┐  │
                       │  │ capture     → classify → infer →       │  │
                       │  │ geofence    → outbox enqueue           │  │
                       │  ├────────────────────────────────────────┤  │
                       │  │ admin API · auth · L2 GCRA · health    │  │
                       │  ├────────────────────────────────────────┤  │
                       │  │ outbox worker + scheduler              │  │
                       │  │ (asyncio, advisory-locked)             │  │
                       │  └────────────────────────────────────────┘  │
                       └───┬─────────────────────┬────────────────┬───┘
               asyncpg 5-10 │         mmap, RO    │        httpx   │
                       ┌────▼──────────────┐ ┌────▼─────────┐ ┌────▼──────────┐
                       │ db  PG16+PostGIS  │ │ geo DB files │ │ outbound      │
                       │     mem_limit 260M│ │ • GeoLite2   │ │ • Telegram    │
                       │                   │ │ • IP2Loc     │ │ • ipwho.is    │
                       │ visits            │ │ • IPinfo     │ │   by /24 only │
                       │ visit_candidates  │ │ • DB-IP      │ │ • Nominatim   │
                       │ geofences (GiST)  │ │ • GeoNames   │ │ (all: timeout │
                       │ outbox · sessions │ └──────────────┘ │  + breaker)   │
                       │ rollups · audit   │                  └───────────────┘
                       └───────────────────┘
```

### 1.1 Why there is no fourth container

| Omitted | Would cost | Why omitted | Trigger to add |
|---|---|---|---|
| Redis / Valkey | ~40 MB, a third stateful service | PostgreSQL handles GCRA rate limiting, the geo cache, and a `SKIP LOCKED` outbox with correct semantics at this volume | Rate-limit write contention becomes measurable, or load exceeds roughly 50x NFR1 |
| Celery / ARQ worker | ~80 MB plus a broker | The outbox pattern gives at-least-once delivery *transactionally*, which is stronger than fire-and-forget | Job latency p95 above 5 s, or the event loop starves |
| Prometheus + Grafana | ~250 MB | Does not fit. Health API plus structured logs cover the need at this scale | Migration to a host with 4 GB or more |
| Node.js runtime | ~80 MB | The SPA is static after build | Never for v1; SSR is not required |

*(M9, ADR-0026:)* `cli` in `docker-compose.yml` is not a fourth container but a **one-off**:
the api's image and settings without its fixed address, behind a `cli` profile so `up`
never starts it. Migrations, `tracelet admin …` (the break-glass recovery, F8.AC8) and
`tracelet geodb …` run as `docker compose run --rm cli …`, while the api is up or down
(ERRORS.md E80).

---

## 2. Capture data flow — the load-bearing design

This flow is the fix for B3 (Instagram webview), B5 (blank screen) and B6 (blocked
requests), and it is why `F2.AC2` is written the way it is. See ADR-0004.

**Governing rule: the HTTP request is the authoritative capture. The client is additive
enrichment that is always allowed to fail.**

```
GET /r/{slug}        (bare /r and /r/ resolve the default link instead — F1.AC3)
 │
 ├─1  resolve slug ─── unknown/inactive ──► 404, leaks nothing               [F2.AC14]
 │
 ├─2  extract client IP
 │      Cloudflare mode: CF-Connecting-IP, ONLY if peer is a verified CF addr [F13.AC6]
 │      direct mode:     peer address
 │
 ├─3  L2 GCRA check ─── over limit ──► 302 to destination, no capture,
 │                                     row stage='rate_limited'              [F11.AC3]
 │      memory pressure (PSI ≥ 20 %) ──► the same, without the limiter     [F15.AC6]
 │
 ├─4  server-side signal extraction (always available, no JS involved)
 │      IP → HMAC + /24|/48 prefix + AES-GCM ciphertext                      [F12.AC1]
 │      ASN, ASN org, ASN type, ISP        ← offline ASN databases
 │      rDNS PTR                          ← resolver, 50 ms budget, cached
 │      header set + HEADER ORDER hash, UA, UA-CH, Accept-Language
 │      HTTP version, TLS version
 │      CF-Ray colo, CF-IPCountry          ← Cloudflare mode only
 │      Referer, UTM
 │
 ├─5  cheap bot gate: facebookexternalhit, LinkedInBot, Twitterbot,
 │      redditbot, WhatsApp, TelegramBot, Slackbot, header anomalies
 │      → classification='crawler', never notified, excluded by default      [F2.AC8]
 │
 ├─6  ══ COMMIT ══  visits row, stage='server'
 │      THE VISIT NOW EXISTS. Everything after this point is optional.       [F2.AC2]
 │
 ├─7  mint enrichment nonce = HMAC(visit_id ‖ ip_prefix ‖ exp), 60 s TTL     [F2.AC6]
 │
 └─8  200 text/html — Jinja2, inline critical CSS, zero external assets      [F2.AC1]
       ├── a small /privacy link only; consent text when asking    [RW-4, row 49]
       ├── <noscript><meta http-equiv="refresh" content="0;url=…">           [F2.AC3]
       ├── CSS-hidden honeypot link + hidden form field                      [F5.AC6]
       └── inline nonce'd JS, additive only:
             • screen, viewport, DPR, colour depth, touch points
             • hardwareConcurrency, deviceMemory
             • WebGL vendor + renderer
             • timezone, language list
             • canvas / audio / font / WebGL hashes
             • headless + spoof probes                                      [F5.AC3-5]
             • geolocation only if already granted, never prompts           [F4.AC1]
             • POST /r {token,…}  fetch(…, {keepalive: true}), sendBeacon   [ADR-0034]
               only on failure; await the answer ≤ 400 ms, then replace()
             • hard redirect timer at link.interstitial_ms, cap 1500 ms      [F2.AC5]
       ├── <noscript><img src=/r?id=<token>&js=0> → js_blocked at once   [ADR-0034]
       └── server_hints: UA tokens, Accept-Language, Client Hints, cf-* [ADR-0034]
                    │
   ┌────────────────┴─────────────────┐
   │                                  │
   ▼ enrichment ARRIVES               ▼ enrichment NEVER ARRIVES
   POST /api/v1/s/{nonce}             (webview blocked it, uBlock killed it,
   • nonce single-use, else 410        JS disabled, tab closed immediately)
   • another /24 of the same mobile
     carrier is accepted (ADR-0032)
   • merge client signals             sweeper, every 30 s:
   • stage='enriched'                 • claims visits older than 90 s
   │                                  • stage='server_only'
   └──────────────┬───────────────────┘
                  ▼
        FINALISATION (identical for both paths)
        ├─ fingerprint → visitor_id, session_fp, fingerprint_id     [ADR-0006]
        ├─ classification: weighted rules → bot_score, spoof_score  [F5]
        ├─ location inference: 11 sources → consensus → strict +    [F4]
        │    advisory + agreement/conflict + candidate rows
        ├─ geofence eval: regions on strict codes; shapes by        [F6.AC5]
        │    ST_Covers over GiST, only with a geopoint      [ADR-0020]
        └─ ══ SAME TRANSACTION ══ outbox INSERT with dedup_key      [F7.AC5]
                  ▼
        outbox worker → Telegram, backoff + jitter, dead-letter      [F7.AC6]
```

### 2.1 Five details that are easy to get wrong

1. **`/r/{slug}` returns 200, never 302.** A 302 gives no collection opportunity, and an
   endpoint that redirects to a URL is the pattern Google Safe Browsing classifies as an
   open redirector — which is B4. The destination comes only from a `links` row.
2. **Route names are deliberately boring.** `/r/`, `/api/v1/s/`, `/api/v1/hp/`.
   EasyPrivacy and uBlock Origin match the substrings `track`, `collect`, `analytics`,
   `pixel`, `beacon`, `telemetry` in URLs. That, not bot detection, is the actual cause
   of B6. A CI test asserts no public route contains them.
3. **The sweeper is not an error path.** For social traffic it may be the *primary* path.
   Spike B (RISKS R5) found enrichment survives the Android Instagram webview; iOS is
   unmeasured. Treat `stage='server_only'` as an expected outcome, not a failure.
4. **The capture route owns its transaction** — the one exception to 5.8. The request
   middleware turns a failed commit into a `500` Problem Details response, right for the
   API and wrong for a visitor, who must be redirected whatever happened (F15.AC7). So
   `capture/service.py` opens and commits its own session, and the route wraps even the
   rendering in a fallback that cannot throw.
5. **Step 4's "header order" cannot be observed.** Caddy is Go, and Go's HTTP server parses
   headers into a map before any handler runs, then writes them back sorted. Measured in
   M2; see RISKS R19. The header *set* survives and is stored (sanitised);
   `header_order_hash` stays `NULL` rather than hold a value that looks like a fingerprint
   and is not one. ASN, ISP, rDNS and connection class in step 4 arrive with M3.

---

## 3. Location inference pipeline

Eleven candidate producers, one consensus stage, three suppression rules, two output
field sets. See ADR-0005; the deep explanation with worked numbers is in
`docs/private/03-LOCATION-INFERENCE-DEEP-DIVE.md`.

```
                    ┌─────────── CANDIDATE PRODUCERS ───────────┐
  consented GPS ───►│ S1  browser geolocation      conf 0.99    │
                    │ S2  GeoLite2-City            offline mmdb │
  IP address   ────►│ S3  IP2Location LITE DB11    offline BIN  │
                    │ S4  IPinfo Lite              offline mmdb │
                    │ S5  DB-IP Lite               offline mmdb │
  PTR record   ────►│ S6  rDNS city-code lexicon   ★ India key  │
  ASN + org    ────►│ S7  ISP org-name parsing                  │
  CF-Ray       ────►│ S8  edge colo → metro        ★ webview-safe│
  CF-IPCountry ────►│     (only in that country, ADR-0040)      │
  IP /24 (out) ───►│ S9  ipwho.is, by prefix      toggleable    │
  browser tz   ────►│ S11 timezone cross-check     rejects only  │
                    └────────────────────┬──────────────────────┘
                                         │  candidates persisted, winners AND losers
                                         ▼
                    ┌─── WEIGHTED CONSENSUS ────────────────────┐
                    │ weight = source_prior                     │
                    │        × evidence_quality                 │
                    │        × agreement_bonus                  │
                    │        × tz_penalty (S11)                 │
                    │ grouped by admin1, then by city           │
                    └────────────────────┬──────────────────────┘
                                         ▼
                    ┌─── SUPPRESSION (each records its reason) ─┐
                    │ (a) REGISTRY ARTIFACT                     │
                    │     winning city == ASN modal centroid    │
                    │     AND no non-DB corroboration           │
                    │     → collapse to country       ★ FIXES B1│
                    │ (b) MOBILE / CGNAT ASN                    │
                    │     → no strict city (advisory still has) │
                    │ (c) HOSTING / VPN / TOR ASN               │
                    │     → all strict levels abstain           │
                    └────────────────────┬──────────────────────┘
                                         ▼
              ┌──────────────────────────┴──────────────────────────┐
              ▼                                                     ▼
    STRICT (threshold-gated)                          ADVISORY (argmax)
    country / admin1 / admin2 / city                  same four levels
    NULL + abstain_reason below threshold             always populated if any
    → drives geofencing, Telegram, exports              candidate existed
                                                      → what the dashboard shows
                                                        (ADR-0018); = strict
                                                        wherever strict emitted
              └──────────────────────────┬──────────────────────────┘
                                         ▼
                    agreement_score · conflict_score · inference_version
```

**Why both field sets exist:** the strict set is what you act on — a geofence alert must
never fire on a guess. The advisory set is what you *learn from* — it is how you see that
the engine thought "Faridabad" and why suppression was right to reject it. Gate 1 chose
this hybrid explicitly (RW-1).

### 3.1 As built in M3

**Where it runs — ADR-0015.** Not in the enrichment request and not in the sweeper: an
`infer` job on the ADR-0009 scheduler, every two seconds, over visits that are finalised
and not yet inferred (`visits.inferred_at IS NULL`). It reads what it needs, runs the
sources **outside any transaction**, then writes the location columns, the network
columns and every candidate in one short conditional write, **one savepoint per visit**.
A failing source is an outcome in the trail; a failing engine or a write the database
refuses becomes `abstain_reason = engine_error | write_refused` with `inferred_at` set,
so no visit can wedge the queue (F4.AC18).

**The address is decrypted in memory, for the length of one inference.** ADR-0007 kept
the ciphertext precisely so inference can run and be re-run; the owner-only, audited
decrypt of API section 7 governs a *person* reading an address, and is unchanged. The
engine never logs the address and never writes it — including inside a PTR record,
which is masked before storage (DATA_MODEL 5.1).

**How consensus weighs sources** (`inference/consensus.py`). Levels are decided
shallowest first, and a candidate only votes at a level if it agrees with every level
already chosen — B2's tolerance made structural. Support for a value is a noisy-OR over
source **families**: the four registry databases and S9 are one; S6 and S7, both the
operator's own naming, another; S8, chosen by Cloudflare's routing, a third (since
`m3.3`); GPS a fourth. Agreement *across* families counts in full; agreement *within* the
registry family counts at `within_family_bonus` (0.25), because four databases repeating
one registry record is the B1 mechanism, not corroboration. Confidence is support × the
value's share of all weight at that level, so disagreement lowers it.

**Consent outranks the network.** The three suppression rules describe what an *address*
can and cannot say. Consented GPS is not derived from the address, so it is exempt: a
visitor on a VPN who has already granted location is located by GPS rather than abstained
on (F4.AC1).

**A strict point exists only with a strict city** (DATA_MODEL 5.3 invariant 11, ERRORS.md
E28). A strict state is not a coordinate, and `geopoint` feeds geofencing.

**Every source appears for every visit.** Candidates go to `visit_candidates`; a source
that produced nothing — disabled, empty, timed out, unavailable, failed — is an
`inference.source_absent` entry in `signals` with its reason and latency.

**The offline databases** (`inference/geodb/`, M3 step 2). Seven files: GeoLite2 City
and ASN, IP2Location LITE DB11, IPinfo Lite, DB-IP City and ASN Lite, and GeoNames
(`cities1000` + admin1 names). Each is installed by streaming to staging with a size cap
and SHA-256 (checked against MaxMind's published hash), unpacking, validating in a
memory-capped subprocess that must answer known lookups, then an atomic rename of a
`current` symlink — so a corrupt download never replaces the serving version (F10.AC4).
Readers are memory-mapped and reopened when `current` moves; no restart. The daily
`geodb_update` job and `tracelet geodb update` are the same code. No download URL is ever
logged or stored, and `Download`'s repr hides URL and credentials (ERRORS.md E31).

**GeoNames does two jobs.** It names a GPS point, and it gives every source one
spelling: a candidate with coordinates is renamed from the GeoNames place it is most
*central* to, among those whose population-scaled cover contains it — so "Bangalore"
and "Bengaluru", or DB-IP's "Kukatpally" and MaxMind's "Hyderabad", vote together
instead of splitting. Only fields a candidate asserts are renamed, and country-only
records are never placed: their coordinates are the country's centroid (ERRORS.md E30).

**`asn_profiles`** walk each ASN's IPv4 space through every installed city database,
counting only records that name a city, and only give an ASN a `modal_share` once it holds
a /18 or more — below that, one point is not evidence of a registry collapse. *(M9, SPEC §11
row 34:)* a manual update or `tracelet geodb update` rebuilds them at once; a scheduled
update leaves them stale, and the `asn_profiles` job rebuilds them in the owner's quiet hour
(`TRACELET_GEODB_PROFILES_HOUR`, 02:00 India time), because on the e2-micro the rebuild slows
every request for minutes (ERRORS.md E79). Staleness is derived: the profiles record the
database versions they were built from.

**Outbound (step 3).** S9 asks ipwho.is — the only external API, ip-api.com having
failed F4.AC5's HTTPS requirement (RISKS R2) — about the visitor's **/24 network
address**, never the host, and caches the answer by prefix for seven days, negative
answers included. Consented visits get a street address from Nominatim, after the
decision; its cache is in memory (rounded to ~11 m, 256 entries, a day), deliberately not
a table, so no second copy of consented addresses outlives visit retention. Both go
through `inference/outbound.py`: a shared GCRA budget in PostgreSQL (ipwho.is 900/day;
Nominatim 4/min, the policy's figure for scheduled use) and a per-process circuit
breaker (five consecutive failures open it for two minutes, then one trial call).
Since M7 a breaker that opens also announces it -- `breaker:<name>` in
`rate_limit_buckets`, with the time it stays open until -- and withdraws it when a call
succeeds, so System Health's banner sees it from either worker; the decision itself
stays in process.
`TRACELET_EXTERNAL_GEO_ENABLED=false` stops both; `street_address_enabled` in the
versioned settings stops Nominatim alone. S10 was dropped (SPEC section 11 row 12, RISKS
R23). A registry-artifact city collapses to the country, not admin1 (row 11, R22).

### 3.2 Accuracy measurement — added in M8 (ADR-0024)

```
ground_truth_labels ──┐
visits (asn, asn_org, is_tor, tz_iana, consent_state, cf_colo) ──┼─► replay ─► score ─► targets
visit_candidates ─────┘    asn_profiles (now) ─┘     consensus.decide()   Wilson    F4.AC13
                                                     under version N
```

`tracelet/accuracy/` holds three pure modules, `replay` (cases to decisions), `metrics`
(proportions, Wilson intervals, populations, per source, per path, the matrix) and `targets`
(F4.AC13 as data), plus `fixture`, the allow-listed export and import. Only `store` and the
router touch the database. The same code serves four callers: `/ground-truth/metrics`,
`/analytics/accuracy`, `tracelet accuracy run|report` and the database-free
`tracelet accuracy check` that CI runs.

- **Nothing is decrypted and nothing is looked up.** Replay reads stored candidates, and
  rebuilds the network facts exactly as the engine does: `asn_org.classify` over the
  visit's ASN and organisation, the current `asn_profiles` overlay, and the visit's `is_tor`.
  An integration test holds replay to the engine's own answer under the same version.
- **Labels never write to `visits`.** The inference job and the replay are independent:
  re-inferring a visit leaves its label alone, and labelling leaves its inference alone.
- **Memory.** A report over a few hundred labels is a few thousand small objects for the
  length of one request: no cache, no new process, no measurable RSS (§6).
- **CI** runs `check` against the committed synthetic fixture always, and against the real
  fixture when the `ACCURACY_FIXTURE` secret is present (the repository is public, so the real
  one is never committed).

---

## 4. Classification pipeline

Weighted rules, not machine learning. ADR-0011; attacker-perspective analysis in
`docs/private/04-ANTI-BOT-DEEP-DIVE.md`.

```
  SERVER-SIDE RULES (always evaluated)          CLIENT-SIDE RULES (when enriched)
  ├ UA denylist / crawler regex                 ├ navigator.webdriver
  ├ header SET vs claimed client  [F5.AC8]     ├ window.chrome absent + Chrome UA
  ├ missing Accept-Language                    ├ WebGL renderer: SwiftShader /
  ├ HTTP/1.0, or Accept: */* only               │   Mesa OffScreen / llvmpipe
  ├ TLS version vs claimed browser             ├ screen.width==0, outerWidth==0
  ├ hosting / VPN / Tor ASN                    ├ empty plugins + desktop UA
  ├ rDNS scanner patterns                      ├ Permissions-API anomaly
  ├ request-rate anomaly per prefix            ├ implausible font count
  └ known-malicious ASN / UA lists   [F5.AC13] └ CDP artefacts
                    │                                        │
                    └──────────────┬─────────────────────────┘
                                   ▼
                    CROSS-CHECKS (the high-signal ones)
                    ├ GPU renderer vs claimed OS      (Apple GPU + Windows UA)
                    ├ deviceMemory present + iOS UA   (Safari never exposes it)
                    ├ UA-CH platform vs UA string
                    ├ browser timezone vs inferred country
                    ├ screen dimensions vs device class
                    └ impossible travel for a known visitor_id
                                   ▼
                    FINGERPRINT COLLISION            [F5.AC7]
                    same fingerprint_id across ≥N ASNs  → is_proxy_suspected
                    many fingerprints behind one prefix → NAT/carrier gateway,
                                                          NOT a proxy
                                   ▼
                    HONEYPOT                          [F5.AC6]
                    hidden link or hidden field touched → automation
                                   ▼
        classification ∈ {human, bot, crawler, datacenter, spam, spoofed, unknown}
        bot_score 0..100 · spoof_score 0..100 · fired signals[] with weights
        agreement_score · conflict_score · classifier_version
```

Every fired rule is stored with its weight and evidence, so no verdict is
unexplainable — required by F5.AC2 and by the brief requirement that the *source* of
every derivation be visible.

### 4.1 As built in M4

`classify/rules.py` is a pure function; `classify/job.py` runs it inside the ADR-0015 job,
after inference and in the same write, with four small reads for context (distinct ASNs
per fingerprint, distinct fingerprints per prefix, visits per prefix in the rate window,
the previous located visit of the same fingerprint). Weights and thresholds are the
`classifier` section of the versioned `inference_settings`; `classifier_version` is
`m9.1+s<version>` (`m4.1` until M9). See the ADR-0011 and ADR-0006 amendments for the decisions.
**Since M9 (ADR-0031)**, an enriched visit on a mobile network keys its `visitor_id` on the
carrier's ASN rather than the /24, and a server-only mobile visit within 60 s of an enriched
one from the same carrier and browser takes that visit's identity (a fifth read).

- **Header set, not order** (SPEC §11 row 7): Fetch Metadata is required of any modern
  browser, `Sec-CH-UA*` of Chromium; the UA-CH platform, mobile flag, brand and major
  version are cross-checked against the UA string. Chrome on Android's "desktop site"
  (Linux UA, Android hint) is exempt.
- **Webviews are protected.** Rules that read a desktop browser's internals
  (`window.chrome`, plugins, `outerWidth`) never fire on an in-app webview, and the
  Fetch-Metadata rule is halved there: a false `bot` on an Instagram visitor costs a real
  alert.
- **Precedence:** crawler, spam, bot, datacenter (hosting ASN or Tor exit), spoofed,
  human, unknown. `human` needs positive evidence: a screen, or for a `server_only` visit a
  recognised browser whose header set raised nothing.
- **Identity** (ADR-0006 as amended): three HMACs from a bucketed canonical form;
  `session_fp`'s daily key is derived from the rotating pepper and the date;
  `server_only` visits get no `fingerprint_id`; impossible travel is per `fingerprint_id`.
- **Exploit probes** on the capture path are matched at capture and stored by pattern
  name only, never the payload.
- **Measured against real headless Chromium** (Playwright, 2026-10-02): plain headless
  scored bot 100 on eight rules; with a real Chrome UA and `webdriver` hidden it still
  scored bot 100 on six, among them a UA-vs-Client-Hints version contradiction.

---

## 5. Cross-cutting concerns

### 5.1 Configuration and secrets

| Kind | Where it lives | Notes |
|---|---|---|
| Secrets (DB password, HMAC peppers, IP key, Telegram token, API keys) | environment variables and `0400` files; the IP key is a file **outside** the DB volume | Never in the database, never logged, never returned by an API — F12.AC3. Each container gets what it uses: the running `api` holds no superuser, raw role or migrate credential (`cli` does, for Alembic), runs with no Linux capability and `no-new-privileges`; Caddy keeps only `NET_BIND_SERVICE` and `DAC_READ_SEARCH` (ERRORS E104) |
| Deployment shape (domain, Cloudflare mode, worker count, memory limits) | `.env`, documented in `.env.example` | Domain-agnostic so one image serves both domain paths — F13.AC5 |
| Runtime behaviour (inference toggles, weights, thresholds, rate limits, retention, quiet hours) | database: inference settings **versioned** (F4.AC14); quiet hours in `app_settings` (M6) | Editable from the dashboard, no restart. Inference settings roll back to any version; other settings are audit-logged with the old and new value, and restoring one is another change |

### 5.2 Trust boundaries

```
  UNTRUSTED  visitor request: every header, cookie, path, query, body.
             Including CF-Connecting-IP unless the peer is a verified
             Cloudflare address. Including the enrichment payload, which is
             attacker-controlled and only ever treated as a claim.       [F13.AC6]
             Development only: CF-Connecting-IP from the `tunnel` network's
             cloudflared, when TRACELET_DEV_TRUSTED_TUNNEL names it; the
             address only, never the edge's colo or country.  [ADR-0025]
  ─────────────────────────────────────────────────────────────────────────────
  SEMI       admin session: authenticated, but role-checked server-side on
             every route, CSRF-validated, and audit-logged.            [F8.AC12]
  ─────────────────────────────────────────────────────────────────────────────
  TRUSTED    offline geo databases (checksum-verified on install),
             the process environment, the IP key file.
  ─────────────────────────────────────────────────────────────────────────────
  EXTERNAL   Telegram, ipwho.is, Nominatim, Brevo (email, ADR-0035), Have I Been
             Pwned's range API (5 hex characters of a password's SHA-1 only):
             responses are data, never instructions; every call has a timeout.
  ─────────────────────────────────────────────────────────────────────────────
  EDGE       Behind Cloudflare (ADR-0033): Caddy trusts Cloudflare's ranges for its
             own log; the app still checks X-Tracelet-Peer-IP itself. The link host
             serves only /{slug} (rewritten to /r/{slug}, ADR-0042), /r, /r/*, /privacy -- in Caddy and in HostGateMiddleware.
```

**The enrichment payload is attacker-controlled.** A client can claim any screen size,
any GPU, any timezone. This is why cross-checks exist and why `spoof_score` is a
first-class output: contradictions between what a client *claims* and what the network
*shows* are the signal. Nothing from the client is ever trusted to make a security
decision.

### 5.3 Error handling

Typed exception hierarchy → one FastAPI handler → RFC 9457 Problem Details. ADR-0013.

```json
{
  "type": "https://tracelet/errors/rate-limited",
  "title": "Rate limited",
  "status": 429,
  "detail": "Too many requests from this network.",
  "instance": "/api/v1/visits",
  "code": "RATE_LIMITED",
  "trace_id": "01JBQ8X2K9YV3M7N4P6R8T0W2Z",
  "errors": []
}
```

A 5xx returns only `type`, `title`, `status`, `code` and `trace_id`. The detail goes to
the log under the same id. Full catalogue in `docs/API.md` section 12.1.

Where the transaction is committed relative to this handler is not an implementation
detail — see 5.8.

### 5.4 Observability

- **Structured JSON logs** via `structlog`, with IP, coordinates and tokens redacted by
  default. A log line must never contain what the database refuses to store in
  plaintext (F12.AC13).
- **`trace_id`** (ULID) generated per request, returned in the response and in the error
  body, attached to every log line, and stored on the visit row.
- **Health API** exposes host and database metrics to the System Health page.
- **No Prometheus, no Grafana** — ADR-0013, with the trigger recorded.

### 5.5 Concurrency model

Two Uvicorn workers under Gunicorn, with request recycling. Async throughout, so the
capture path never blocks on the rDNS resolver, an outbound geo API, or Telegram.
Consequences of running two processes, each handled explicitly:

- **Rate limits must be shared**, so GCRA state lives in PostgreSQL (F11.AC8).
- **Multi-step auth state must be shared**, so the MFA challenge, the enrolment confirm
  token and the Telegram verification code live in `auth_challenges` rather than in
  process memory. Held per process, login succeeded only when the follow-up request
  happened to reach the same worker — about half the time (docs/ERRORS.md E10).
- **The scheduler must be single-instance**, so periodic jobs take a PostgreSQL
  advisory lock; only one worker runs them (ADR-0009).
- **The outbox claim must be safe**, so jobs are claimed with `FOR UPDATE SKIP LOCKED`.

The general rule, since this has now cost one real bug: **any state that must survive from
one HTTP request to the next is shared state, and on this deployment shared means
PostgreSQL.** There is no third option — no Redis (ADR-0010) and no sticky sessions at the
edge.

### 5.6 Graceful degradation

Full matrix in SPEC F15.AC6. The one rule that governs all of it:

> **The redirect must never fail.** If the database is down, if inference collapses, if
> Telegram is unreachable, if the visitor is rate-limited — the visitor still reaches the
> destination. Degrade the telemetry, never the journey.

**The one case that needed a mechanism: the database is down.** The destination lives in
the database, so an outage would leave nowhere to send anyone. Each worker keeps a small
cache of live links, refreshed on every successful lookup and consulted **only** when the
database cannot answer. A link this worker has served before still redirects; a link it
has never seen gets an honest "temporarily unavailable". The cache is never the source of
truth while the database is up, so an edited destination takes effect on the next request
(F1.AC8).

**The case M9 added: the box is too slow** (ADR-0028, ERRORS.md E82). The load test on the
e2-micro left 500 visitors waiting past Caddy's 10 s: nothing bounded a capture, and the
redirects shared an event loop with the scheduler on a throttled vCPU. Now each worker loads
every link into that cache at start and every 30 s, and watches its own event-loop lag,
captures in flight and memory pressure. **Overloaded**, a capture is answered from the cache
with no database work, its minimal `rate_limited` row waits in a bounded buffer
(`capture/overload.py`) until the worker recovers, and the scheduler pauses everything but
the outbox and the sweeper. **Not overloaded**, a capture slower than 1 s is answered from
the cache and finishes recording behind. Telemetry degrades in visible stages (full,
unenriched, buffered, counted); the journey is the same in all of them. A worker whose cache
has never loaded still asks the database, bounded.

**Warm before serving** (ERRORS E92). A fresh api process used to pay one-time costs on
its first capture -- statement compilation and preparation, the encryption key -- and on
its first inference -- opening every geo database and building the GeoNames index on the
event loop. On the e2-micro the first put the first visitor after every restart past the
1 s deadline (a plain redirect, no enrichment), and the second flashed the overload
banner. The lifespan now builds the geo toolkit and runs the capture path once, in a
rolled-back transaction, before serving; bounded at 20 s, and a failure is only logged, so
a slow database still cannot stop the process starting (NFR3.AC2).

**And when the api cannot answer at all** (ADR-0029): saturated, wedged, restarting during a
deploy, or down. The api keeps one small redirect page per live link in the `fallback`
volume (`capture/fallback_pages.py`; rewritten with the link cache every 30 s and at once
after any link edit, so a deactivated link loses its page immediately). Caddy proxies `/r` with
a 3 s response timeout, against the api's own 1 s deadline; on a refused connection or that
timeout, `handle_errors` serves the link's page (503, a `meta refresh` to the stored
destination, the baseline security headers and a no-script CSP), the default link's page for
bare `/r`, or "temporarily unavailable". Nothing in a page comes from the request but the slug,
which names a file only through the app's own pattern. Those visits are not recorded; Caddy's
access log shows them. This is the last stage, and the only one the api takes no part in.

Missing configuration degrades a column, not the visit: no stable pepper means no
`ip_hmac`, no key file means no `ip_enc`, no session secret means no enrichment nonce. Each
is logged on every request, and the visit is still recorded and redirected.

### 5.7 Time

`timestamptz` in UTC everywhere. ISO-8601 in every API payload. Rendered in the admin
preferred timezone, defaulting to `Asia/Kolkata`. Rollup day boundaries are computed in
a configured reporting timezone, stored explicitly, so a chart never silently shifts.

**As built in M5:** the reporting timezone is `TRACELET_REPORTING_TZ` (default
`Asia/Kolkata`, validated at boot). Days *and hours* are cut in it -- India is UTC+05:30,
so a UTC hour straddles every Indian one. Each built day records the zone it was built in
(`rollup_state.reporting_tz`), so changing the setting makes every day "unbuilt" and
answered from raw rows until `tracelet analytics rebuild` runs, rather than serving
buckets cut in the old zone. The admin's own `timezone` (`PATCH /auth/me/preferences`)
only changes how timestamps are displayed.

### 5.8 The request transaction boundary

Added in M1, after a bug that reported a failed transaction as `200 OK` and in doing so hid
a second bug for most of a session (docs/ERRORS.md E11).

**The session is owned by middleware, not by a dependency.** The conventional FastAPI
pattern —

```python
async def get_db():
    async with session_scope() as session:
        yield session
```

— commits in the dependency's **teardown**, and FastAPI runs teardown *after* the response
has been generated. A commit that fails there cannot change the status code, so a
constraint violation at COMMIT reaches the client as complete success. Middleware can do
what the dependency cannot: it holds the response object, so it commits first and replaces
the response with a `500` if the commit fails.

**The rollback policy is deliberate:**

| Outcome | Transaction | Why |
|---|---|---|
| 2xx / 3xx | commit | the obvious case |
| **4xx** | **commit** | the handler chose this outcome, and what it wrote is part of the decision — a failed login must keep its audit row (F8.AC16) |
| 5xx or an unhandled exception | roll back | nobody chose this outcome |

Committing on a 4xx is the unusual half, and it is load-bearing: the audit rows that matter
most to anyone investigating an intrusion are written by requests that then fail. Without
it, the only authentication events in the log are the successful ones.

**It has a price, and the price must be respected.** A handler that mutates and *then*
rejects will commit that mutation. Such a handler must validate **before** mutating, or roll
back explicitly. Getting this wrong turned a `409 LAST_OWNER` into a commit-time `500`
(docs/ERRORS.md E14), and the same rule applies to every route added from here on.

Events that must be recorded *although the request failed* — a rejected password, a bad
code, a lockout — are written on their own connection and committed immediately
(`audit.record(..., independent=True)`), so they survive even a 5xx rollback.

`/healthz` skips session creation entirely: it runs every ten seconds and would otherwise
spend a pool slot reserved for maintenance (6.2).

**A streamed response outlives its request's session.** The visit export (F9.AC15) is a
`StreamingResponse` whose body is generated after the middleware has committed and
closed the request's session, so the generator opens its own session and reads through a
server-side cursor. It holds one pool connection for the length of the download.

### 5.9 The analytics read path — added in M5

ADR-0016. The dashboard reads rollups, and says when it did not.

```
 visits ──► projection.py ──┬──► rollup job (5 min: yesterday+today; daily: last 7 days
   (raw)    one SQL          │     + up to 31 never-built days) ──► rollup_visit_daily
            definition per   │                                       rollup_visit_hourly
            measure and      │                                       rollup_visit_dim_daily
            dimension        │                                       rollup_state
                             └──► raw fallback (same expressions, the caller's filters)

 request ──► VisitFilter ──► sources.py: every filter a rollup dimension? window on local
             (F9.AC13)       bucket boundaries? every day built in this zone?
                               yes ─► rollup subquery ┐  identical column names, so the
                               no  ─► raw subquery    ┘  endpoint cannot tell them apart
                             ──► response.meta: computed_from, refreshed_at, stage_mix
```

- **A raw visit is projected as a cell of size one** -- the rollup's own column names,
  `visit_count = 1` and every conditional count `0` or `1` -- so each endpoint is written
  once against "a cell source". A parametrised integration test runs every endpoint both
  ways over the same rows and requires identical output.
- **Rebuild, never increment.** A refresh deletes and re-inserts whole local days under
  one blocking advisory lock (two refreshes interleaving on a day would be a primary-key
  violation). A re-inferred, re-classified or purged visit is reflected the next time its
  day is rebuilt.
- **Per-visit questions are always raw**: map points, unique visitors (a distinct count
  does not add), the visitor view, the list and the export.
- No new process and no new dependency. The jobs run in the ADR-0009 scheduler; the raw
  path is bounded by retention (≤ 90 k visits at the design load).

### 5.10 The dashboard — added in M5

Static assets served by Caddy, no runtime cost (F14.AC4). Four rules shape it:

- **The URL is the filter state** (`src/filters.ts`, F9.AC13). URL keys are the API's
  parameter names; presets resolve to whole local days in the reporting timezone (from
  `/auth/me`), so a preset is served from rollups rather than forcing raw rows with a
  window that starts at an arbitrary minute.
- **Every chart and table renders inside `Panel`** (F9.AC18), which has a written state for
  loading, error (with trace id), empty (with a caller-supplied reason) and data, plus the
  stage mix and data source underneath (F9.AC20). Tested for every state.
- **Every payload is parsed by zod** before a component sees it; schemas are typed against
  the generated client (API section 14).
- **Accessibility is structural** (NFR7): native controls and native `dialog`/`popover`
  overlays, a skip link, a visible focus ring, decal patterns wherever colour separates series
  (ADR-0019), and every chart's data as a table. Theme contrast is tested from the stylesheet.
- **One design system** (M5.5, docs/DESIGN.md, ADR-0019): tokens in `index.css`, about 25
  primitives in `components/ui/`, the shell in `components/shell/` (sidebar, header, page header,
  filter toolbar, command palette), and styles in `styles/` -- tokens only, scanned by tests.

**Design system** (M5.5): tokens, primitives, page template and the UI rules every
milestone follows are in `docs/DESIGN.md`; the stack choices (owned primitives, native
`dialog`/`popover`, Inter, Lucide, the chart theme and decal policy) are ADR-0019.

Pages are lazy routes, so ECharts (with zrender split out) and Leaflet download only when a
page that uses them opens. The theme is per admin (`PATCH /auth/me/preferences`). The
Geography map uses no tiles: land, sea and borders are self-hosted outlines in theme
colours, and the dashboard makes no third-party request (ADR-0017).

---

## 6. Memory budget

The binding constraint. NFR6 requires steady state at or below 700 MB of 1024 MB;
**restated in M9** (SPEC §11 row 37) to what the e2-micro measures at NFR1 load: at most
760 MB in use with at least 200 MB available. The table is the design budget; §6.5 has
the measured figures, which supersede it where they differ.

| Component | Tuning | Expected RSS |
|---|---|---|
| Debian minimal host + dockerd | Ops Agent and OS-config agent stopped (ADR-0026) | ~180 MB (measured ~195, §6.5) |
| `db` PostgreSQL 16 + PostGIS | `shared_buffers=96MB`, `max_connections=24`, `work_mem=4MB`, `effective_cache_size=256MB`, `maintenance_work_mem=32MB` | ~210 MB |
| `api` gunicorn + **1** uvicorn worker (ADR-0028 amendment: two did not fit under load) | pydantic-core, asyncpg, SQLAlchemy; `.mmdb` files `mmap`'d read-only so they are page cache, **not** RSS | ~230 MB |
| `caddy` | static file serving + TLS | ~25 MB |
| **Steady state** | | **~645 MB** |
| **Headroom** | | **~379 MB** |
| Swap | | 2048 MB |

### 6.1 First measurement — M0, idle, development hardware

Measured 2026-09-26 with `docker stats`, all three containers healthy, after 200
requests through Caddy:

| Container | Measured | Limit | Projection |
|---|---|---|---|
| `api` | **136 MiB** | 420 M | ~230 MB |
| `db` | **20 MiB** | 260 M | ~210 MB |
| `caddy` | **16 MiB** | 64 M | ~25 MB |
| **Containers total** | **~173 MiB** | | ~465 MB |

**What this does and does not tell us.** The `api` and `caddy` figures are encouraging
and are unlikely to fall further. The `db` figure is **not** evidence the projection
was wrong: `shared_buffers` is shared memory allocated lazily, and this instance holds
one table, no data and two connections. It will rise substantially with real data,
concurrent backends and the rollup queries.

Above all, this was measured on a 16-core development machine with 8 GB available to
Docker, **idle**. It is a sanity check that nothing is grossly over budget, not
evidence for NFR6. The only measurement that settles NFR6 is the M9 load test on the
actual e2-micro, under load, with CPU steal and swap in play (RISKS R6, E in the
spike log).

### 6.2 Connection budget

The pool is **per process**, so the peak is `pool_max x workers`, and the
maintenance reserve comes out of the same `max_connections`:

```
  20 pool_max  x  1 worker    =  20 peak application connections   (production, M9)
  10 pool_max  x  2 workers   =  20                                 (the alternative)
  24 max_connections  -  4 reserved  =  20 available
```

The 4 reserved connections exist so `pg_dump`, the monthly restore-verify job and
an interactive `psql` can still connect while the application pool is saturated --
which is exactly when a backup must not fail. The arithmetic is validated at boot
by `Settings`, and a violation refuses to start rather than failing later under
load. `TRACELET_DB_MAX_CONNECTIONS` must be kept in step with the
`max_connections` value in `docker-compose.yml`.

### 6.3 Transient spikes, each mitigated

| Spike | Size | Mitigation |
|---|---|---|
| Argon2id verification | 32 MB, one at a time | **Pinned to `m=32MiB, t=3, p=1`. Library defaults of 64 MiB to 1 GiB would OOM the box on one login.** Since ERRORS E96 every hash and verification runs in one dedicated thread per worker (`crypto.hashing.off_loop`), so concurrent attempts queue rather than overlap, and the event loop -- the redirect path -- keeps running while one hashes |
| `pg_dump` | ~40 MB | Scheduled off-peak, streamed and compressed. A subprocess of the API, inside its `mem_limit` (ADR-0022) |
| `pg_restore` into `tracelet_verify` | ~40 MB, plus the database's size on disk while it exists | Monthly, off-peak; refuses to start without the free disk; the scratch database is dropped whatever the outcome (ADR-0022) |
| `tl restore` (bare-metal) | `pg_restore` inside the `db` container's limit; the dump twice on disk (the copy and the container's `/tmp`) | By hand, once, before the api starts, into a new volume only; the copies are removed afterwards (ADR-0030) |
| Geo database update | ~150 MB | **The riskiest one.** Streams to disk, validates in a memory-capped subprocess, atomic symlink swap, off-peak. A failed update must never take down capture — RISKS R4 |
| Analytics aggregate | `work_mem` bounded | Dashboard reads rollups, not raw rows — F9.AC19 |

**Long-lived in-process state added in M2** (CLAUDE.md section 5 requires stating it):

| State | Bound | Expected RSS |
|---|---|---|
| Links cache, per worker | 1,000 entries, oldest evicted | Under 0.5 MB at the bound; a few KB at realistic link counts |
| Scheduler, per worker | Two asyncio tasks | Negligible. The lock-holding session is one pooled connection for the length of a tick |
| Jinja2 environment, per worker | Four compiled templates | Under 1 MB |
| Cloudflare range table | 22 networks, module constant | Negligible |
| Argon2 thread, per worker (E96) | One thread, idle between sign-ins | A thread stack, a few hundred KB resident; the 32 MiB working set only while hashing, as before |

**Added in M3:**

| State | Bound | Expected RSS |
|---|---|---|
| GeoNames index, per worker | ~35 k places: all of India plus 15 000+ elsewhere, `array` coordinates, interned names | **Measured +9 MB** (78 to 87 MB max RSS, production image, 2026-09-29) |
| Open geo-database readers, per worker | Seven files, all memory-mapped | Page cache, not RSS: the files total ~470 MB, and a lookup touches a handful of pages |
| S6 resolver pool | 4 threads, module constant | Negligible |
| rDNS canary state | One boolean, ten-minute TTL | Negligible |

`asn_profiles` computation is **not** in-process: it runs in a subprocess capped at 1.5 GB
of address space, at `nice 19`, after each location or ASN database update (a scheduled one
waits for the quiet hour, §3.1). *(M9,
E79:)* measured on the development PC at **13.9 s** of CPU and a 131 MB peak with the
maxminddb C extension (`MODE_AUTO`); with the pure-Python reader it had been 130 s, which on
the e2-micro ran into the 900 s timeout and starved the workers. The e2-micro figure is in
§6.5.

### 6.4 Two dependency decisions that bought headroom

- **Shapely was eliminated** because PostGIS does the geometry. Choosing PostGIS
  removed a Python dependency rather than adding one.
- **`reverse_geocoder` was rejected** because it drags in `numpy` and `scipy`, roughly
  80 MB. Offline reverse geocoding is implemented against GeoNames `cities1000`, filtered
  to India plus places of 15 000+ elsewhere, with 1-degree grid buckets and haversine in
  pure Python — **measured at 9 MB per worker** in M3.

Before merging anything that adds a dependency, a container, or a long-lived in-process
cache, state its expected RSS. That is a review gate, not a suggestion.

### 6.5 Measured on the e2-micro — M9

The first figures from the real box (`us-central1-a`, Debian 12, `pd-standard` 30 GB,
2 GB swap), and the load test's (`docs/LOADTEST.md`).

| What | Measured | Note |
|---|---|---|
| Host, no container running, after cleanup and reboot | ~195 MB unreclaimable (166 MB anon) | Against §6's ~180 MB. GCP's guest agent (~88 MB) and OS-config agent (~63 MB) are most of it; the Ops Agent is stopped (ADR-0026) |
| Containers idle after deploy | api 159 MiB, db 65 MiB, caddy 23 MiB | Host `available` 335 MB |
| Disk, cache-cold | 37–121 MB/s sequential, 185–311 random 4 KiB reads/s (3–5 ms) | Better than `pd-standard`'s per-GB figures suggest, but every swapped page costs milliseconds |
| CPU | ~0.8 of 2 vCPUs accounted over a 400 s busy window, almost no "steal" | Shared-core throttling; burst credits make back-to-back runs differ |
| Host memory at NFR1 load (the final burst test) | 722 MB average, 752 MB peak, 217 MB minimum available | One worker, no swap for `api` and `caddy`, OS-config agent off (ADR-0028 amendment). NFR6.AC1 as restated (SPEC §11 row 37) |
| Containers after the restore drill, idle | host 688 MB used, 281 MB available | 2026-10-11, the rebuilt box with every geo database reinstalled |
| `asn_profiles` rebuild | 387 s, `nice 19`, mapped pages bounded (E79) | No request failed; `/healthz` median 0.77 s during it against 0.063 s idle |

Two consequences shape operations. A background job's duration on this box is a
measurement here, not a projection from the development PC (E79). And memory pressure first
shows as swapped program memory and a slow `dockerd`, so the redirect path does not depend on
`dockerd`'s DNS (ADR-0026 amendment).

---

## 7. Disk budget

30 GB total. At 500 visits per day with 180-day retention:

| Item | Estimate |
|---|---|
| OS + Docker images | ~4 GB |
| PostgreSQL data: ~90 k visits, ~720 k candidate rows, rollups, indexes | ~1.5 GB |
| Offline geo databases: ~470 MB serving (IP2Location 231, DB-IP City 127, GeoLite2 City 65, GeoNames 32, IPinfo 24, two ASN files 22), the previous version of each kept for rollback, one download staged at a time | **~1.2 GB** (revised in M3 from 0.6 GB) |
| Backups: 7 daily + 4 weekly, compressed | ~1.5 GB |
| WAL, logs, scratch | ~1 GB |
| **Total** | **~9.2 GB**, comfortable |

Growth is monitored on the System Health page, with a banner below a configurable
threshold (F10.AC14). No table partitioning in v1: 90 k rows does not need it, and
adding it early would be complexity without benefit.

---

## 8. Dependency ledger

ES5 requires justification for every dependency, including what was considered instead.

This ledger is the **complete v1 list**. Installation is incremental: each
milestone installs only what it uses, so it stays obvious which milestone owns
which dependency and nothing unused occupies memory on a 1 GB box. M0 installed
the framework, database and tooling rows only.

**M1 added four Python rows and no frontend rows:** `argon2-cffi`, `pyotp`,
`cryptography` and `httpx`. `httpx` was previously a *dev* dependency used by the test
client; Telegram delivery makes it a runtime one (ADR-0008 makes Telegram the recovery
channel, so it is on a user-facing path). Nothing else moved.

**M1 added no frontend dependency**, which is worth stating because two ledger rows
tempted it. `react-router` is listed for M5, where nested dashboard layouts and
URL-shareable filter state earn it; M1 has five flat routes and uses a ~60-line
`src/router.ts` instead. `zod` is listed for M5 with the generated client; M1 narrows the
six auth payloads by hand, the same way M0 narrowed `/readyz`. Both arrive when they pay
for themselves.

**M5 added the frontend rows ADR-0003 reserved for it, and two of its own; no Python
row.** `react-router`, `@tanstack/react-query`, `zod`, `echarts`, `leaflet` and
`tailwindcss` arrive as listed. New: `@tailwindcss/vite`, Tailwind 4's build plugin (the
v4 replacement for a PostCSS config), and the dev-only `@types/leaflet`. `vitest` is now
installed and in CI (job `9b · vitest`). Production memory cost: **zero** -- all of it is
static assets served by Caddy (F14.AC4). The Natural Earth boundaries are a data asset,
not a dependency (ADR-0003 amendment).

**M5.5 adds two frontend rows and no Python row** (ADR-0019): `@fontsource-variable/inter`
(only its two Latin font files are referenced, declared in `index.css`) and `lucide-react`
(imported only through `components/icons.ts`, enforced by ESLint). Production memory cost:
**zero** -- static assets. Download cost: 48 KB for the Latin font face on first load, cached.

**M8 adds one development-only image and no runtime dependency** (ADR-0025):
`cloudflare/cloudflared:2026.8.0`, the `tunnel` compose service, pulled only with the
`tunnel` profile, so a phone can reach the development stack for labelling. Considered
instead: an ngrok-style service (an account and a third party in the request path), and
waiting for the M9 deploy (declined by the owner). Production memory cost: **zero** (never
started there); 96 MiB `mem_limit` where it runs. M8's accuracy code is plain Python on
existing dependencies (no numpy, CLAUDE.md §5).

**M9.2 adds two Python rows and no frontend row** (ADR-0035): `email-validator` and
`dnspython`, both pure Python, imported only on the admin path (the capture path never
loads them). Expected RSS: about 6 MB once the first address is checked. Brevo and Have I
Been Pwned are reached through the existing `httpx`. The Caddy image gains the edge profiles
(`caddy/edge/`) and no module.

**M9 adds two workstation-only images and no runtime dependency.**
- `mcr.microsoft.com/playwright/python:v1.63.0-noble` with `playwright==1.63.0`
  (`qa/Dockerfile`, the `live-check` service, its own `live` profile so `tl verify` never
  pulls 3.5 GB): `tl live-check <url>` tests headers and CSP against a deployed URL in
  Chromium, Firefox and WebKit, which F13.AC2 asks for by test, not inspection. The same
  method was the owner-approved QA approach since M5.5; M9 commits it. Considered instead:
  `curl` header checks alone (no browser enforcement, so no proof the policy blocks
  anything) and a hosted scanner (a third party, and no positive controls).
- `grafana/k6` for the load test, ADR-0027.

Production memory cost of both: **zero**. Neither is ever started on the VM.

### Python

| Dependency | Justification | Considered instead |
|---|---|---|
| `fastapi` | ASGI framework; async is mandatory for parallel geo lookups with timeouts on the capture path; OpenAPI generation feeds the typed TS client | Django (sync-first, heavier), Litestar (thinner ecosystem) |
| `uvicorn[standard]`, `gunicorn` | ASGI server plus worker supervision with request recycling | uvicorn alone (no supervision or recycling) |
| `pydantic`, `pydantic-settings` | Strict typing at every boundary and typed configuration from the environment | hand-rolled validation |
| `sqlalchemy[asyncio]` 2.0 | Typed 2.0 mappings for admin CRUD; the hot capture path uses raw SQL on the same pool | raw asyncpg only (loses migrations tooling and typed models) |
| `geoalchemy2` | PostGIS column types in SQLAlchemy. **Still not installed in M6.** Geofence evaluation reads geometry only inside one `ST_Covers` query, so `geofences.area` and `center` stay unmapped like `visits.geopoint`, and every statement that touches them names its PostGIS function in SQL. Install it only if the geofence editor's reads and writes become unwieldy without it | raw SQL for all geometry (chosen so far) |
| `alembic` | Forward-only reviewed migrations. Worth the dependency on its own | hand-written SQL migrations |
| `asyncpg` | Fastest async PostgreSQL driver | psycopg3 async (comparable; asyncpg chosen for pool ergonomics) |
| `psycopg[binary]` | **Sync** driver, used by Alembic only. Migrations have no reason to be async, and a sync driver makes a failed migration far easier to read | running Alembic on asyncpg (works, but every failure arrives wrapped in async machinery) |
| `argon2-cffi` | Argon2id password hashing, the current standard | bcrypt (no memory-hardness) |
| `pyotp` | TOTP; small, focused, well-audited | hand-rolled RFC 6238 |
| `cryptography` | AES-256-GCM for IP at rest; HMAC | `pycryptodome` |
| `httpx` | Async outbound with timeouts, to external geo APIs and Telegram | `aiohttp` (heavier), `requests` (sync, would block the loop) |
| `maxminddb` | Reads `.mmdb` — GeoLite2, IPinfo Lite **and** DB-IP Lite all ship this format — memory-mapped, so a database is page cache, not RSS (CLAUDE.md section 5). **Zero dependencies.** Replaced `geoip2` in M3 with the owner's approval: `geoip2` is a thin wrapper over this reader plus a web-service client, and installs aiohttp, requests and about ten more packages for a client Tracelet never uses (it has `httpx`) | `geoip2` (same reader, twelve extra packages), a hand-written mmdb parser |
| `IP2Location` | IP2Location LITE ships a proprietary BIN format. Zero dependencies | converting BIN to mmdb ourselves, a maintenance liability |
| `jinja2` | Server-rendered capture page; already a FastAPI-adjacent standard. **Installed in M2.** Autoescaping is the reason: the destination and the nonce are interpolated into attributes and an inline script | f-string templating, unsafe for HTML |
| `structlog` | Structured JSON logs with redaction processors | stdlib logging plus a custom formatter |
| `psutil` | Host CPU, RAM, disk, swap, uptime for System Health. **Installed in M7**, reading the host's `/proc` mounted read-only at `/host/proc` (`psutil.PROCFS_PATH`, F10.AC15). No temperature since SPEC §11 row 40, so `/sys` is no longer mounted | parsing `/proc` by hand |
| system: `postgresql-client-16` (PostgreSQL apt repository) | `pg_dump` and `pg_restore` for backups and restore-verification, run by the API's scheduler (ADR-0022). **Added in M7**: only the two binaries, copied from a build stage (about 4 MB; the package whole is ~120 MB, nearly all Perl); RSS only while a job runs | Debian's `postgresql-client` 17 (its `pg_restore` emits settings a 16 server rejects), a backup container (a second scheduler and idle memory), `docker exec` into `db` (needs the Docker socket) |
| `python-ulid` | Sortable `trace_id`, better index locality than UUID4 | `uuid4` (no time ordering) |
| **Rejected: `shapely`** | — | Unnecessary once PostGIS owns the geometry |
| **Rejected: `reverse_geocoder`** | — | Drags in numpy + scipy, roughly 80 MB on a 1 GB box |
| **Rejected: `pandas`** | — | Aggregation belongs in SQL; would not fit the budget |
| **Rejected: `celery` / `arq`** | — | Requires a broker; the outbox is transactionally stronger — ADR-0009 |
| dev: `pytest`, `pytest-asyncio`, `ruff`, `mypy`, `types-psutil` (M7: psutil ships no type information, and `mypy --strict` needs it) | Test and quality toolchain | — |
| **Rejected: `testcontainers`** | — | CI PostgreSQL is a GitHub Actions service container; no dependency needed |
| `email-validator`, `dnspython` | **M9.2 (ADR-0035).** Email is now sent, so an address an owner enters must be deliverable: RFC 5321/5322 syntax with IDNA 2008, then MX / null-MX / A lookups through dnspython's asynchronous resolver, 3 s budget. M1 rejected the pair (ERRORS E9) because nothing was sent; login inputs still use the constrained string in `auth/types.py` | a hand-written RFC 5322 parser (IDNA and octet limits are easy to get wrong), DNS over HTTPS through `httpx` (sends every admin's domain to a third party), SMTP `RCPT` probing (port 25 blocked on GCP, unreliable) |
| **Rejected for now: `ua-parser`** | — | Its rule set compiles into every worker for a precision nothing in M2 consumes. `capture/useragent.py` answers the questions M2 needs -- which webview, which preview fetcher, roughly what device -- and returns `None` rather than guessing. M4's classifier is the place to revisit it, with evidence of what the modest parser gets wrong |
| **Rejected: a QR-code renderer** | — | `qrcode`/`segno` would save one or two admins a single manual entry at enrolment. Every authenticator app accepts a typed base32 secret, so the enrolment page shows the secret and the `otpauth://` URI instead (`auth/totp.py::provisioning_hint`). Worth revisiting if the admin count grows |

### Frontend

| Dependency | Justification | Considered instead |
|---|---|---|
| `react`, `react-dom` | Component model with the deepest ecosystem for the specific libraries this project needs | SvelteKit (thinner Geoman and ECharts integration), HTMX (wrong tool for a drawing canvas and cross-filtered charts) |
| `typescript`, `vite` | Strict typing; fast build to static assets | — |
| `@tanstack/react-query` | Server-state cache, polling for System Health, request deduplication | hand-rolled fetch hooks |
| `react-router` | Routing with URL-shareable filter state (F9.AC13) | hash routing |
| `tailwindcss` | Utility CSS with design tokens; three themes via CSS custom properties | plain CSS modules |
| `echarts` | **One** dependency covering line, bar, calendar heatmap, Sankey, gauge, geo and treemap, with canvas rendering that survives 90 k points | Recharts (no calendar heatmap or Sankey, SVG struggles at volume), visx (much more assembly), Chart.js (weaker chart variety) |
| `leaflet` + `@geoman-io/leaflet-geoman-free` | Polygon and circle drawing with vertex editing. **M5 installs Leaflet only**, drawing self-hosted outlines with no tiles (ADR-0017: CARTO's keyless basemap ended). **M6 adds Geoman 2.20.2 (MIT)** after its CSP spike passed in three engines (ADR-0020 decision 8): 74 KB gzipped JavaScript with its lodash, turf and polyclip dependencies, and 6.5 KB of CSS, in the geofence editor's lazy chunk only (UI-24). No basemap (ADR-0020 decision 1) | MapLibre GL (prettier vector, but free vector styles need a key you declined), Mapbox (paid), own drawing tools on Leaflet's API (ADR-0020's fallback: smaller, but vertex editing, snapping and drag would be ours to write and test) |
| `zod` | Validates API payloads at runtime. Generated types prove the *contract*; zod proves the *payload* | trusting generated types (a schema drift becomes a runtime crash) |
| `@tailwindcss/vite` | **M5.** Tailwind 4's build integration; generates the utilities from the theme tokens at build time | PostCSS plugin plus config file (v3's arrangement, more moving parts) |
| dev: `@types/leaflet` | **M5.** Leaflet ships no types; strict TypeScript needs them (ES1) | hand-written declarations for the parts used |
| *data:* Natural Earth boundaries | **M5.** Countries (India point of view) and every country's first-order divisions, named as GeoNames names them, public domain, simplified and committed (0.8 MB + 6.3 MB in per-country files, fetched on demand). **Rebuilt by ADR-0041** in three tiers from one shared topology: world, country and close, the close tier taking its coastline from OpenStreetMap | a GeoJSON CDN at runtime (a third-party request and a CSP exception), MapTiler (a key) |
| *data:* OpenStreetMap land polygons | **ADR-0041.** The close tier's coastline (zoom 8 and 9, the geofence editor only): `land-polygons-split-4326`, ODbL 1.0, credited on the map; the derived files are published under ODbL. Natural Earth keeps every land and division border, so disputed borders are unchanged. Build input only (890 MB, SHA-256 pinned); the committed output is per division, fetched on demand | Natural Earth only (a 1:10M generalisation, angular at zoom 9), geoBoundaries (a different source and licence per country; India's from 2011), GSHHG (LGPL, last updated 2017) |
| `topojson-client` | **ADR-0041.** Decodes the boundary tiers: quantized TopoJSON, with each coast and border stored once, about a third of the GeoJSON size. ISC, about 3 KB gzipped, in the maps' lazy chunks only | GeoJSON (larger, and no shared edges to draw once), a hand-written decoder (more code to test) |
| dev: `mapshaper` | **ADR-0041.** Builds the tiers in `web/scripts/build-boundaries.mjs`: flat mosaic of divisions and countries, weighted Visvalingam in Web Mercator, island and sliver handling, TopoJSON output. MPL-2.0, build time only, never bundled | turf + topojson-server (no topology-aware simplification or mosaic), GDAL/ogr2ogr (a native toolchain in the tools image), Python with shapely (a second build language) |
| dev: `@types/topojson-client` | **ADR-0041.** Types for the decoder under strict TypeScript | hand-written declarations |
| `@fontsource-variable/inter` | **M5.5.** Inter Variable, self-hosted under `font-src 'self'` (ADR-0019); Latin and Latin-Extended faces only, tabular figures for every number; SIL OFL 1.1 | system fonts only (metrics differ per OS, so density cannot be tuned once), Geist or IBM Plex (fine; Inter was the owner's brief), a font CDN (a third-party request and a CSP exception) |
| `lucide-react` | **M5.5.** About 40 line icons in one consistent 1.5 px style, imported per icon through the registry so only named icons are bundled; ISC | a hand-drawn SVG sprite (design work with no product value), Heroicons, Phosphor or Tabler (comparable; Lucide's set is widest in one style) |
| *vendored:* Nayuki's QR Code generator | **M7.7.** The link builder's QR code (F1.AC12), drawn in the browser. One MIT TypeScript file, `web/src/vendor/qrcodegen.ts`, copied **verbatim** at commit `3c6d0b3` (SHA-256 and the two marked additions in ADR-0023), reviewed before commit (pure computation); not an npm package, so no lockfile change. Loaded only in the link builder's lazy chunk: **5.5 KB gzipped** with the builder itself (14.3 KB raw) | writing the encoder (≈1.5 days, less tested), `uqr` or `qrcode-generator` from npm (a package-manager surface for code we can read once), a QR image service (a third-party request: F13.AC2) |
| dev: `openapi-typescript` | Generates the TS client from FastAPI OpenAPI; CI fails on drift | hand-maintained types |
| dev: `@types/node` | `vite.config.ts` and `eslint.config.js` are Node code, so `tsc --noEmit` needs Node types. Dev-only, zero runtime cost | dropping the `@/*` path alias to avoid `node:url` — rejected, the alias is worth more than the type package costs |
| dev: `eslint`, `prettier`, `vitest` | Quality toolchain | — |
| **Not a dependency: shadcn/ui** | Component source is copied into the repository, so it adds no runtime package | a component library as a dependency |
| **Rejected: `echarts-for-react`** | — | A roughly 30-line hook does the job without another package |

---

## 9. Repository layout

```
tracelet/
├── CLAUDE.md
├── Makefile                        # thin wrapper; delegates to scripts/tl
├── scripts/
│   ├── tl                          # THE task runner. Single implementation: dev tasks,
│   │                               #   release / deploy / restore (ADR-0026, ADR-0030)
│   └── guard_private_docs.sh       # CI: fails if docs/private/ is ever tracked
├── docker-compose.yml              # caddy, api, db; one-off `cli`; profiled tools:
│                                   #   api-tools, web-tools, tunnel, live-check, k6
├── docker-compose.prod.yml         # release host: image tags instead of builds (ADR-0026)
├── .env.example
├── .gitignore                      # includes docs/private/ and secrets/
├── .dockerignore
├── Caddyfile                       # TLS, headers and CSP, fallback pages (ADR-0029)
├── commitlint.config.cjs
├── secrets/ip_key                  # GITIGNORED: the AES-256 key (ADR-0007)
├── db/init/
│   ├── 01-extensions-and-roles.sh  # first boot: PostGIS, citext, 3 roles, grants
│   └── 02-restore-check.sh         # the scratch-database template (ADR-0022)
├── deploy/host/                    # the VM's baseline: journald, rsyslog, sysctl,
│                                   #   DuckDNS cron (ADR-0026; tl host-setup)
├── qa/                             # live_check.py: headers and CSP against a deployed
│                                   #   URL, three engines (tl live-check)
├── loadtest/                       # k6 capture.js, drills.sh, VM samplers (ADR-0027)
├── api/
│   ├── Dockerfile                  # stages: deps → dev (toolchain) → production
│   ├── pyproject.toml
│   ├── openapi.json                # GENERATED, committed; CI fails on drift
│   ├── alembic/                    # forward-only migrations
│   ├── src/tracelet/
│   │   ├── main.py                 # app factory, middleware, lifespan
│   │   ├── config.py               # pydantic-settings
│   │   ├── errors.py               # typed hierarchy → RFC 9457
│   │   ├── db/                     # engine, pool; request_session.py owns the
│   │   │                           #   per-request transaction and commits BEFORE
│   │   │                           #   the response leaves (5.8)
│   │   ├── net.py                  # which client address to believe (F13.AC6)
│   │   ├── capture/                # /r/{slug}, enrichment, honeypot, /privacy, the
│   │   │                           #   link cache and overload (ADR-0028), fallback
│   │   │                           #   pages (ADR-0029), links and visits APIs
│   │   ├── analytics/              # ADR-0016: filters, projection, rollups, sources
│   │   ├── inference/              # sources/ S1..S11, consensus, suppression,
│   │   │                           #   engine.py (ADR-0015), geodb/ updates, data/
│   │   ├── classify/               # rules and scoring (ADR-0011), visitor identity
│   │   │                           #   (ADR-0006)
│   │   ├── accuracy/               # ground truth and replay (ADR-0024)
│   │   ├── geofence/               # PostGIS evaluation, regions, GeoJSON
│   │   ├── notify/                 # outbox, Telegram client, alert types
│   │   ├── workflow/               # annotations, saved views
│   │   ├── audit/                  # the append-only audit writer
│   │   ├── auth/                   # sessions, TOTP, recovery, CSRF, admins; passwords
│   │   │                           #   (pepper, strength), emailcheck, channels (ADR-0035/36)
│   │   ├── ratelimit/              # GCRA in PostgreSQL
│   │   ├── health/                 # host metrics, geo DB status, degradation
│   │   ├── lifecycle/              # retention, purge, backup, restore check,
│   │   │                           #   adoption after a restore (ADR-0030)
│   │   ├── crypto/                 # AES-GCM envelope, Argon2id, HMAC
│   │   ├── worker/                 # the scheduler (ADR-0009)
│   │   └── cli/                    # tracelet admin | geodb | inference | analytics |
│   │                               #   accuracy | backup
│   ├── spikes/                     # measurement scripts (Spike A); never in the image
│   └── tests/
│       ├── unit/
│       └── integration/            # API + real PostgreSQL + PostGIS, never a double
├── web/
│   ├── Dockerfile                  # builds the SPA, then serves it from Caddy
│   ├── Dockerfile.tools            # eslint/prettier/tsc/openapi-typescript
│   ├── scripts/build-boundaries.mjs  # public/geo/ outlines (ADR-0017)
│   └── src/
│       ├── api/                    # clients, zod schemas over generated/, React Query
│       ├── components/             # Panel (F9.AC18), EChart, map, shell, ui primitives
│       ├── pages/                  # sign-in, dashboard/, configure/, health/,
│       │                           #   settings/, groundtruth/
│       ├── styles/                 # tokens and primitives (DESIGN.md)
│       ├── vendor/qrcodegen.ts     # vendored encoder (ADR-0023)
│       └── theme.ts                # semi-dark default, light, dark
└── docs/
    ├── KICKOFF.md SPEC.md ARCHITECTURE.md DATA_MODEL.md API.md DESIGN.md
    ├── MILESTONES.md RISKS.md ERRORS.md RUNBOOK.md LOADTEST.md
    ├── plans/                      # owner-approved enhancement plans (M5.6-M7.7)
    ├── decisions/ADR-0001..0030
    └── private/                    # GITIGNORED — owner explainer track
```

---

### 9.1 Why the task runner is a script, not a Makefile

`scripts/tl` is the single implementation of every developer task; the `Makefile`
only delegates to it. The reason is the documented dev environment: Windows 11 with
Docker via WSL (SPEC C5). `make` is not present in Git Bash on a stock Windows
host, so a Makefile-only interface would fail exactly where the project is
developed. POSIX `sh` runs in Git Bash, in WSL and in CI alike.

Both entry points work and cannot diverge, because only one of them contains logic:

```bash
make verify            # where make exists (WSL, CI, Linux)
./scripts/tl verify    # everywhere, including Git Bash
```

Every task runs inside a container, so neither Python nor Node is required on the
host. The `api-tools` and `web-tools` compose services exist for that and sit
behind the `tools` profile, so `up` never starts them and the running `api` image
stays production-lean with no dev dependencies.

## 10. Change protocol

| Change | Required before the code |
|---|---|
| New or altered component, data flow, or cross-cutting concern | Update this document |
| Any architectural decision | **New ADR first** |
| Schema, index, or invariant | `DATA_MODEL.md` + an Alembic migration in the same commit |
| Endpoint, payload, or error shape | `API.md` + regenerate the TS client |
| New dependency | A row in the section 8 ledger, with the rejected alternative and the expected RSS |
| Requirement change | Propose, wait, then amend `SPEC.md` section 11 |
