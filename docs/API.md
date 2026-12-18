# API — Tracelet

**Status:** approved at Gate 3, 2026-09-25.
Any change to an endpoint, payload, or error shape updates this document **and**
regenerates the TypeScript client in the same commit. CI fails on drift (F14.AC9).

**Base URL.** `https://{TRACELET_DOMAIN}`
**Admin API prefix.** `/api/v1`
**Content type.** `application/json` for all admin routes. `text/html` for the capture
page and `/privacy`.
**Time.** Every timestamp is ISO-8601 with an explicit UTC offset.
**Pagination.** Cursor-based on every list route: `?limit=50&cursor=<opaque>`; the
response carries `next_cursor`, which is `null` on the last page. **No offset
pagination** — it is unstable while rows are being inserted.

---

## 1. Route naming rule — not optional

No public path or query key may contain `track`, `collect`, `analytics`, `pixel`,
`beacon`, or `telemetry`. Content blockers match those substrings in URLs and will
silently kill the request; that is the root cause of B6, not bot detection. A CI test
asserts this (F2.AC11, F14.AC11).

This is why the capture route is `/r/{slug}`, enrichment is `/api/v1/s/{nonce}`, and the
honeypot is `/api/v1/hp/{token}`. **Since ADR-0034** the page reports to `POST /r`, a script-less
browser loads `GET /r?id=<token>&js=0`, and the honeypot is `/r/h/{token}`: everything public lives
under `/r`, so the link host (ADR-0033) needs no other route. The older paths stay for pages served
before the change. No JSON key the page sends contains a blocked word either (`collectMs` became
`prepMs`).

---

## 2. Authentication and authorisation

| Aspect | Behaviour |
|---|---|
| Mechanism | Opaque 256-bit session token in a cookie. **No JWT** — ADR-0008 |
| Cookie | `__Host-tracelet_session`, flags `HttpOnly; Secure; SameSite=Strict; Path=/` |
| MFA | TOTP mandatory. A session that has not completed TOTP reaches **no** `/api/v1` route except the auth routes |
| CSRF | Every state-changing request needs `X-CSRF-Token` matching the session secret **and** a valid `Origin` — F8.AC11 |
| Roles | `owner` full; `analyst` read-only. Checked server-side on every route |
| Revocation | Immediate, per session |

**Role failures return `403` with `code: "FORBIDDEN_ROLE"`. Unauthenticated requests
return `401` with `code: "UNAUTHENTICATED"`.** The distinction is deliberate: `403` for a
valid session lacking rights, `401` for no valid session.

---

## 3. Public capture surface

### `GET /r/{slug}`

The tracking link. **Returns 200 `text/html`, never a 3xx** (F2.AC1) — a 302 offers no
collection opportunity and is the pattern Safe Browsing classifies as an open
redirector (B4).

**`GET /{slug}` on the link host** — the same, rewritten by Caddy with the query kept
(ADR-0042). Not on the main site or the dashboard host, where it would shadow the app.

**`GET /r` and `GET /r/`** — the same, through the **default link** (F1.AC3 as amended). Both
spellings answer directly, never with a slash redirect. With no default, or an inactive one,
the answer is the same 404 as an unknown slug. It is not a fallback: a bad slug is still a
404.

| | |
|---|---|
| Auth | None |
| Rate limit | L2 GCRA per IP prefix: 30/min (burst 10) **and** 300/hr (burst 60) (F11.AC2) |
| Side effects | Commits a `visits` row with `stage='server'` **before responding** (F2.AC2) |

**Responses**

| Status | Meaning |
|---|---|
| `200 text/html` | Capture page: without a location request a blank page with one small `privacy` link (SPEC §11 row 49); with one, the consent text and `Continue without sharing` with the real destination href; `<noscript>` meta-refresh, hidden honeypot, inline nonce-scoped enrichment script |
| `302` | **Rate-limited only.** Redirects straight to the destination with no capture, recorded as `stage='rate_limited'`. The human is never punished for abuse control (F11.AC3) |
| `404 text/html` | Unknown, inactive, or archived slug. Leaks nothing about which links exist (F2.AC14) |
| `503 text/html` | The visit could not be recorded. **If the destination is known, the page still redirects** immediately (F15.AC6). It is known if the link was served by this worker before -- a small in-process cache of live links, consulted only when the database cannot answer |
| `503 text/html` | The database is unreachable **and** this link is not in the cache. The one outcome that cannot redirect, because there is nowhere to redirect to; the page asks the visitor to retry |

The response embeds the enrichment nonce: a single-use HMAC over `visit_id`, the IP
prefix, and an expiry, with a 60 s TTL (F2.AC6).

**Since ADR-0034:** `Accept-CH: Sec-CH-UA, Sec-CH-UA-Mobile, Sec-CH-UA-Platform,
Sec-CH-UA-Model` (never `Critical-CH`, which would repeat the navigation); the CSP adds
`img-src 'self'` for the no-script marker; the page's config carries `token` (was `nonce`) and
`waitMs: 400`. Every visit stores `server_hints` and, once finalised, a `capture_mode` (below).

**Behind Cloudflare (ADR-0033):** on the link host only `/r`, `/r/`, `/r/*` and `/privacy` exist;
anything else is a plain `404` from Caddy and, should routing ever be wrong, from the application.

**As shipped in M2.** Every response carries its own CSP nonce authorising only the
inline blocks this server rendered, and `Cache-Control: no-store` -- a cached interstitial
would be served without reaching the server, and the visit would never be recorded. The
page is identical for link-preview fetchers; serving them something different would be
cloaking. No exception reaches a visitor: a failure while rendering falls back to a fixed
string that still redirects (F15.AC7).

---

### `POST /api/v1/s/{nonce}`

Client enrichment. **Additive and always allowed to fail** — nothing visitor-visible
depends on it (ADR-0004).

**Request**

```json
{
  "screen": { "w": 1170, "h": 2532, "dpr": 3.0, "colorDepth": 24, "touchPoints": 5 },
  "viewport": { "w": 390, "h": 664 },
  "hardware": { "cores": 6, "deviceMemoryGb": null },
  "gpu": { "vendor": "Apple Inc.", "renderer": "Apple A16 GPU" },
  "locale": { "tzIana": "Asia/Kolkata", "tzOffsetMin": 330, "languages": ["en-IN","en"] },
  "hashes": { "canvas": "…", "audio": "…", "font": "…", "webgl": "…" },
  "probes": {
    "webdriver": false, "chromeObject": true, "pluginCount": 0,
    "permissionsAnomaly": false, "fontCount": 84, "outerWidth": 390
  },
  "geolocation": {
    "state": "granted",
    "lat": 12.9716, "lng": 77.5946, "accuracyM": 18.0
  },
  "honeypot": { "linkClicked": false, "fieldFilled": false },
  "timing": { "pageLoadMs": 142, "collectMs": 37 }
}
```

Every field is optional. **The payload is attacker-controlled and treated only as a
claim** — it is cross-checked against server-observed signals, never trusted
(ARCHITECTURE section 5.2).

| Status | Meaning |
|---|---|
| `204` | Merged. Visit finalised, `stage='enriched'` |
| `410` | Nonce expired, already consumed, or bound to a different prefix -- unless both prefixes belong to the same mobile carrier (ADR-0032, SPEC §11 row 38). Logged with the reason: `mac_mismatch`, `network_mismatch`, `expired`, `consumed_or_finalised`, `malformed` |
| `413` | Payload above cap |
| `422` | Schema violation. Field-level `errors` returned |
| `429` | Over limit |

**As shipped in M2:**

* The payload is capped at **16 KB** (`413` above it; Caddy's 64 KB body cap is the outer
  bound). Unknown keys are **ignored, not rejected**: a newer page talking to an older API
  must degrade to fewer signals, never to a `422` that loses all of them.
* A `422` does **not** spend the nonce -- validation runs before the conditional update,
  so a malformed first attempt can be retried (the lesson of docs/ERRORS.md E15).
* `geolocation.state` is one of `granted`, `denied`, `prompt`, `unavailable`, `unsupported`
  or `timeout`. The page consults the Permissions API and **never shows a prompt** (F4.AC1
  as amended, RISKS R20). `prompt` -- permission not yet decided, so not asked -- is stored
  as `consent_state='not_asked'`. `unsupported` -- no Permissions API, so the page cannot
  know without prompting -- and `timeout` -- permission granted but no position before the
  redirect -- are stored, like `unavailable`, as `consent_state='unavailable'` with the
  reason in `signals`. Coordinates are stored
  only with `granted`; with anything else they are dropped, not rejected. See RISKS R20.
* `probes` is validated and **not yet persisted**: what a headless-browser probe *means*
  is M4's decision. `hashes.audio` is always `null` from the M2 page -- an
  `OfflineAudioContext` render is too slow for the interstitial.
* Client hashes are re-hashed to a fixed 16 bytes before storage, since the client can
  send anything in those fields.
* The page sends the enrichment ~150 ms before its redirect, with whatever geolocation
  answer exists by then.

### `POST /r` -- the page's report (ADR-0034)

The same payload as `POST /api/v1/s/{nonce}` below, plus `"token"` -- the page's token -- in the
JSON body. Same answers (`204`, `410`, `413`, `422`, `429`), same single use, same 16 KB cap.
The page sends it with `fetch(..., {keepalive: true})` (`navigator.sendBeacon` with the same
JSON only if `fetch` throws or rejects) and waits for the answer at most 400 ms before it
leaves; the hard timer at `interstitial_ms` is unchanged. Client Hints the capture response
asked for (`Sec-CH-UA-Model` above all) arrive on this request and are merged into
`server_hints.ch_followup`. A successful report sets `capture_mode='client_js'`.

### `GET /r?id={token}&js=0` -- the no-script marker (ADR-0034)

Loaded only by a browser that runs no script (`<noscript><img>` on the capture page). **Always
`200 image/gif`, a 1x1 transparent GIF, `no-store`**, whatever happened. With a genuine token
(MAC and prefix, expiry ignored) for a visit still awaiting its report, the visit is finalised
at once as `server_only` with `capture_mode='js_blocked'` and a `client.script_blocked` signal.
Never a capture: `GET /r` captures through the default link unless **both** `id` and `js` are
present. Limited like the honeypot.

### `GET /r/h/{token}` · `GET /api/v1/hp/{token}`

Stealth honeypot (F5.AC6). Always returns `204` regardless of outcome, so a probe learns
nothing. Records the hit and marks the visit as automation. Deliberately not named in a
way a filter list would match.

The token is the visit's enrichment nonce. **Expiry is ignored** -- an automated client
can follow the link long after the page loaded, and that late hit is the evidence wanted --
but the MAC and the prefix binding still hold, so nobody can trip someone else's visit.
Limited to 10/min per prefix; over the limit it still answers `204`.

### `GET /privacy`

Public privacy notice (F2.AC13). Lists every data category collected, every inference
source **including any enabled external service**, retention periods, and the required
CC-BY attributions for DB-IP Lite and GeoNames.

Retention periods and the external-service statement are rendered from live
configuration, so the notice cannot drift from what the system does. **Since ERRORS E105**
the periods are the `retention_policy` row the dashboard edits and the purges obey, not the
environment's first-boot seed. It also carries the
GeoLite2, IP2Location LITE and IPinfo attributions. The inference sources are the full M3
set, named from M2 so the notice is already complete when M3 enables them -- **re-verify
against the enabled sources at M3 and before the M9 deploy.**

### `GET /healthz` · `GET /readyz`

No auth. `/healthz` is liveness, with no detail. `/readyz` returns `503` when the database is
unreachable or migrations are pending (F15.AC5); each check says ok or what is wrong, and
names no version (PostGIS is `installed`, ERRORS E105).

---

## 4. Admin authentication

**Shipped in M1.** The table below is the implemented contract; `api/openapi.json` and the
generated TypeScript client are regenerated from it and checked for drift by CI (F14.AC9).

| Method | Path | Role | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/auth/login` | — | Step 1. `{email, password}` → `200 {mfa_token, expires_at}` |
| `POST` | `/api/v1/auth/mfa` | — | Step 2. `{mfa_token, code}` → `204` + `Set-Cookie` + `X-CSRF-Token` |
| `POST` | `/api/v1/auth/recovery-code` | — | `{email, code}` → `204` + session + `X-Recovery-Remaining` |
| `POST` | `/api/v1/auth/logout` | any | `204`, revokes the current session |
| `GET` | `/api/v1/auth/me` | any | Current admin, role, TOTP state, `recovery_codes_remaining`, `csrf_token`, theme, timezone, and (M5) `reporting_tz`, the zone analytics buckets are cut in |
| `PATCH` | `/api/v1/auth/me/preferences` | any | `{theme?, timezone?, health_refresh_seconds?}` → the `/me` body. Theme `semi_dark` (default), `light` or `dark`; timezone an IANA name. **Added in M5** (F9.AC16). `health_refresh_seconds` `5`, `15` (default), `30` or `60`: how often System Health polls for this admin, also on `/me` (F10.AC1, **added in M7**). Display only, so not audited |
| `POST` | `/api/v1/auth/reset/request` | — | `{email}` → **always `202`**. The link goes to the account's chosen channel, Telegram or a verified email address, else the other verified one, **after** the response is sent (ADR-0035, ERRORS E93). Audited as `admin.password_reset_requested` `{channel, delivery: "queued"}` and then `admin.password_reset_delivered` `{channel, delivered}`. Only the newest link is live: a request retires the earlier ones, and a completed reset retires the rest (ERRORS E98) |
| `POST` | `/api/v1/auth/reset/confirm` | — | `{token, new_password}` → `204`, revokes every session |
| `POST` | `/api/v1/auth/password` | any | `{current_password, new_password}` → `204`, revokes every **other** session. A wrong current password is `422` on `current_password` (`INCORRECT`), counts toward the lockout and is audited (ERRORS E103) |
| `POST` | `/api/v1/auth/enroll` | — | `{token, password, email_token?}` → `200 {secret, otpauth_uri, recovery_codes[], hint, confirm_token}` — **returned exactly once**. `email_token` is the `ev` of an emailed invitation; a genuine one verifies the address (ADR-0035) |
| `POST` | `/api/v1/auth/totp/confirm` | — | `{confirm_token, code}` → `204` + `Set-Cookie`. Activates the account **and signs in** |
| `POST` | `/api/v1/auth/totp/regenerate-codes` | any | `{current_password, code}` → `200 [10 codes]`, invalidates the old set. **Both factors again** (ERRORS E100): a wrong pair is `403 STEP_UP_FAILED`, naming neither, and counts toward the lockout; reaching it also revokes this session. `423` while locked |
| `GET` | `/api/v1/auth/sessions` | any | Own active sessions |
| `DELETE` | `/api/v1/auth/sessions/{id}` | any | Revoke one of your own. Another admin's is `404`, not `403` |
| `POST` | `/api/v1/auth/telegram/verify/start` | any | `{chat_id}` → `202`, sends a code to that chat |
| `POST` | `/api/v1/auth/telegram/verify/confirm` | any | `{code}` → `204`, trusts the chat for recovery |
| `POST` | `/api/v1/auth/email/verify/start` | any | `202`: emails a single-use 24-hour link to your address. `503 DEPENDENCY_UNAVAILABLE` when email is not configured or the provider is unreachable; `422 UNDELIVERABLE` (field `email`) when the provider refuses the message. 3/hr per admin (ADR-0035) |
| `POST` | `/api/v1/auth/email/verify/confirm` | — | `{token}` → `204`; `404` for an unknown, used or expired token, or one whose address is no longer the account's. 10 per 15 min per network |

**`/me` since ADR-0035/0033** also carries `email_verified`, `email_bounced`,
`email_bounce_reason`, `recovery_channel` (`telegram` or `email`), `signin_alerts`,
`email_available`, `telegram_available` and `link_base_url`. **`PATCH /me/preferences`** also
takes `recovery_channel` (only a verified channel: else `422 CHANNEL_NOT_VERIFIED`) and
`signin_alerts` (only with a verified channel: else `422 NO_VERIFIED_CHANNEL`); either change is
audited as `admin.account_channel_changed` with old and new values. **Sign-in alerts**, when
on, follow every successful `/mfa` and `/recovery-code` after the response.

**Password rules since ADR-0036** add `TOO_PREDICTABLE`, `TOO_WEAK` and `BREACHED` to the
field codes on `new_password`, and `TOO_COMMON` now also covers a password built around a
common word.

### 4.1 Four things that differ from the Gate-3 design

Each is a consequence of building it, and each is recorded here rather than left for a
reader to discover from the code (CLAUDE.md §2).

**`/totp/enroll` became `/enroll`, and takes the invitation token.** Enrolment is the
*unauthenticated* first use of a one-time link, not an action by a signed-in admin. The old
path implied a session that cannot exist yet.

**`/totp/confirm` takes a `confirm_token` and returns a session.** The account has no
session and *cannot* have one — the CHECK constraint forbids `active` without
`totp_enrolled_at` — so confirmation needs some other proof of who is confirming. Taking an
admin id from the request would let anyone activate any pending account with a code from
their own authenticator, which is a complete authentication bypass. The one-time token
issued by `/enroll` is that proof.

It then issues the session directly. Both factors have just been proved — the password at
`/enroll`, a live code here — and asking for a second code would be refused as a replay,
because the step just accepted is now the stored high-water mark (F8.AC5).

**`/telegram/verify/start` and `/confirm` are new.** The design had a single
`POST /api/v1/admins/{id}/telegram/verify`. Verification is two steps by nature — send a
code to the proposed chat, then prove it arrived — and it is a *self-service* action on your
own recovery channel rather than an owner administering someone else, so it sits under
`/auth`.

**`X-Recovery-Remaining`** on the recovery-code response, so the UI can warn when the set
runs low without a second round trip.

### 4.2 Enumeration resistance (F8.AC10)

Login, reset-request and recovery-code responses are **identical in body and
indistinguishable in timing** for existing and non-existing accounts, including a dummy
Argon2 verification on an unknown identifier — measured at 1.01x by hand, and asserted
within 3x by an integration test. **Since ERRORS E96** a recovery-code attempt is always ten
verifications — one per unused code, padded with dummies, never stopping at a match — for a
real account and an unknown address alike, with its own timing test. `/auth/reset/request` returns `202` whether or not the
account exists, whether or not it has a verified chat, and whether or not delivery
succeeded; the truth goes to the audit log. That is enumeration resistance, not a bug, and a
client must not add a friendlier per-status message that undoes it.

`/auth/mfa` reports a **replayed** code as invalid rather than as reused, for the same
reason: telling a caller their code was correct-but-spent confirms they hold a real code.

### 4.3 Sessions and CSRF

The session is an opaque server-side row, delivered as a `__Host-tracelet_session` cookie
with `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/` and no `Domain` (F8.AC2, ADR-0008).
Nothing readable by script is ever handed to the client, so there is no token in
`localStorage` for an injection to steal.

Every state-changing request must carry **both** an acceptable `Origin` (or `Referer`) and
the session's CSRF secret in `X-CSRF-Token` (F8.AC11). The token is returned in that header
by `/auth/mfa`, `/auth/totp/confirm` and `/auth/recovery-code`, and in the body of
`/auth/me` as `csrf_token`.

> **Read that header case-insensitively.** The stack normalises `X-CSRF-Token` to
> `X-Csrf-Token`. A client that indexes a plain object by the exact name it sent finds
> nothing, and every subsequent state-changing request fails with a 403 that looks like a
> server bug.

A new session means a new CSRF secret, so a client that caches the token across a
re-authentication will start collecting 403s.

### 4.4 Rate limits

`login` 5 per 15 min per identifier (burst 5) and 20/hr per prefix (burst 10); `mfa` 10 per
15 min per prefix; `reset/request` 3/hr per identifier; `recovery-code` 10/hr per prefix
(burst 5, checked first, since E96) and 5/hr per identifier — deliberately the tightest,
because each attempt costs ten Argon2 verifications at 32 MiB and is therefore a
memory-amplification vector as well as a credential one (F8.AC9, ADR-0010). Every Argon2
verification runs in one worker thread, never on the event loop (E96).

Separately, **eight consecutive failures lock the account for 30 minutes** and answer
`423 ACCOUNT_LOCKED` with a retry hint. A failure is a wrong password **or, since ERRORS
E97, a wrong authenticator code**; only a completed sign-in (both factors, or a recovery
code) clears the count — a correct password alone does not — except that a lockout that has
run out starts a fresh count. Reaching the lockout at `/mfa` spends the challenge, and `/mfa`
answers `423` while the account is locked. The limiter throttles a network; the lockout
protects one identity from a distributed attempt that stays under the per-prefix limit.

**A 429 announces itself, and that is deliberate** (F8.AC9 as amended 2026-09-28, SPEC
section 11 row 6). `Retry-After` is required by F11.AC10, and a limit the admin cannot see
is one they keep retrying into. What a refusal may **not** do is differ between an existing
and a non-existing account — the bucket is keyed on the submitted identifier before any
lookup, so an address that has never existed is throttled identically, and an integration
test compares the two responses field by field.

---

## 5. Admin management — `owner` only

**Shipped in M1.** Every call writes an `audit_log` row (CLAUDE.md invariant 9).

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/admins` | List, with `last_login_at` derived from the audit log |
| `POST` | `/api/v1/admins` | `{email, display_name, role, send_email?, confirm_domain?}` → `201 {admin, enrollment_url, enrollment_expires_at, email_domain, email_sent, email_error}`. Creates `pending_enrollment`. **No password is ever set here** (F8.AC15). The address is checked first (ADR-0035): `422` with `INVALID_EMAIL`, `DISPOSABLE_DOMAIN`, `LIKELY_TYPO` (overridden by `confirm_domain`), `DOMAIN_NOT_FOUND`, `DOMAIN_REFUSES_MAIL` or `NO_MAIL_SERVER`; `email_domain` is `verified`, `unverified` (DNS could not answer) or `skipped`. With `send_email`, the invitation is also emailed (10/hr per owner) |
| `GET` | `/api/v1/admins/{id}` | One admin |
| `PATCH` | `/api/v1/admins/{id}` | `{display_name?, role?, status?}`. Refuses anything that would remove the last active owner → `409 LAST_OWNER` |
| `DELETE` | `/api/v1/admins/{id}` | `204`. Your own account → `422`; see below |
| `POST` | `/api/v1/admins/{id}/enrollment-token` | Optional `{send_email}` → `201 {url, expires_at, email_sent, email_error}`, single-use, 24 hours. **Only while the admin is `pending_enrollment`**, else `409 ADMIN_NOT_PENDING`; the new link retires any earlier one (ERRORS E98) |

Every admin in `GET /api/v1/admins` also carries `email_verified`, `email_bounced`,
`email_bounce_reason` and `recovery_channel` (ADR-0035).

There is deliberately **no way to set another admin's password.** An owner invites, and the
invitee sets their own through a one-time link, so no default password exists anywhere in
the system and an owner cannot impersonate a colleague with a password they know. **Since
ERRORS E98 that holds server-side too:** a setup link is issued only for a pending admin, and
`/auth/enroll` refuses (as a dead link, `404`, audited `admin.enrollment_refused`) a link for
a disabled admin, or one an owner issued for an active admin. Only the host's
`tracelet admin reset-totp` (F8.AC8, E17) may re-enrol an active account.

### 5.1 `409 LAST_OWNER`, and why DELETE answers `422` instead

`PATCH` returns `409 LAST_OWNER` for a demotion or a disable that would leave zero active
owners (F8.AC13).

`DELETE` does not, sequentially, and the reason is worth stating because the Gate-3 design
assumed otherwise. Deleting requires the owner role. If the actor is an active owner and the
target is somebody else, then the actor *is* a remaining active owner and the target was
never the last one. The only reachable case is an owner deleting themselves, which is
refused first, on its own terms, as `422 VALIDATION_FAILED` — it is a mistake at any role.

`409` on this route therefore exists only for the concurrent case: two owners deleting each
other at the same moment, where the row lock and the deferred trigger decide it. Both paths
are covered by integration tests.

**Changing a status to anything other than `active` revokes that admin's sessions
immediately**, because "disabled" that takes effect at session expiry means nothing for up
to twelve hours.

---

## 6. Tracking links

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/links` | any | List with per-link visit counts |
| `POST` | `/api/v1/links` | owner | Create |
| `GET` | `/api/v1/links/{id}` | any | Detail |
| `PATCH` | `/api/v1/links/{id}` | owner | Update. Destination change is audit-logged with old and new (F1.AC8) |
| `POST` | `/api/v1/links/{id}/clone` | owner | Rotate a burned slug, keeping configuration (F1.AC9) |
| `POST` | `/api/v1/links/{id}/default` | owner | Set default; clears the previous atomically |
| `POST` | `/api/v1/links/{id}/archive` | owner | Archive |
| `DELETE` | `/api/v1/links/{id}` | owner | `409 LINK_HAS_VISITS` if referenced — archive instead (F1.AC10); with `?with_visits=true`, a permanent delete of the link and its visits (SPEC §11 row 25) |
| `GET` | `/api/v1/links/{id}/delete-preview` | owner | Exactly what a permanent delete would remove. **M7** |

**Create / update body**

```json
{
  "slug": "ig-bio",
  "label": "Instagram bio",
  "destination_url": "https://example.com/landing",
  "is_active": true,
  "interstitial_ms": 700,
  "notify_policy": { "inside": "high", "outside": "normal", "undetermined": "normal", "automated": "silent" },
  "ask_location": false
}
```

`destination_url` validation: `https` scheme, publicly-resolvable host, no embedded
credentials, length ≤ 2048 (F1.AC2). A rejection returns `422` with a field-level error.

`ask_location` (F1.AC11, ADR-0021): `true` makes the capture page ask for the visitor's
location, with consent text, and wait up to 15 s for the answer; default `false`. Changing it
is audited like any other field. *Added in M6.*

`notify_policy` (F1.AC5): each of `inside`, `outside` and `undetermined` is `high`, `normal`
or `silent`, defaulting to `high`, `normal`, `normal`. `automated` accepts only `silent`;
anything else is a field-level `422`, because automated traffic never notifies (CLAUDE.md
invariant 6). An omitted key takes its default. How the policy combines with a geofence's
`notify_priority` is SPEC §11 row 18. *`undetermined` and the `automated` restriction were
added in M6.*

**The destination is only ever read from this row. Never from a request parameter,
header, or path** (F1.AC7, F13.AC3).

### 6.1 As shipped in M2

* **Responses** carry `capture_url` (the full share address: `https://<link host>/{slug}`, or
  `/r/{slug}` on the main site when there is no link host, ADR-0042) and `visit_count`.
  `GET /api/v1/links` hides archived links unless `include_archived=true`.
* **Slugs are normalised to lower case** before they are validated, matching the capture
  path, which accepts any case (docs/ERRORS.md E24). A slug differing only in case is a
  duplicate. `privacy` and `cdn-cgi` are reserved (422).
* **Destination rejections** carry a field-level code: `NOT_HTTPS`, `CREDENTIALS_IN_URL`,
  `NO_HOST`, `TOO_LONG`, `SELF_REFERENCE` (a destination on this site would loop back into
  the capture surface), `UNRESOLVABLE`, `NOT_PUBLIC`. *Every* resolved address must be
  public, not the first: a split-horizon name with one private record is the case worth
  refusing. The server never fetches the destination, so this is not SSRF defence -- it
  stops an owner sending visitors to an internal host by mistake.
* **`PATCH` may change the slug**, which retires the old one immediately. To rotate a
  burned slug while keeping the old one working, `clone` instead.
* **`clone`** takes `{"slug": …, "label"?: …}`. The copy keeps the destination, interstitial
  and notification policy and is not the default; the original keeps its visits and is
  left as it was.
* **The default.** The first non-archived link becomes the default. `POST
  …/{id}/default` on an archived link is `422`. Archiving or deleting the default while
  another live link exists is `409 DEFAULT_LINK_REQUIRED`. What the default *does* is not
  yet specified by any requirement; see docs/DATA_MODEL.md section 4.1.
* **Every write** is owner-only and writes an `audit_log` row: `link.created`,
  `link.updated` (with `{from, to}` for each changed field -- F1.AC8), `link.cloned`,
  `link.default_changed`, `link.archived`, `link.deleted`.

### 6.2 Permanent delete — added in M7 (SPEC §11 row 25)

`GET /api/v1/links/{id}/delete-preview` returns `{slug, is_default, archived, visits,
visit_candidates, rollup_rows, geofences_updated: [{id, name}], geofences_deactivated: [{id,
name}]}` and deletes nothing. `DELETE /api/v1/links/{id}?with_visits=true` then removes, in one
transaction, the link, its visits and their candidates, and its rollup rows (foreign keys
cascade); removes it from every geofence's `link_ids`, switching off a geofence that was scoped
to it alone; and leaves queued alerts to send. `204`. It works on archived links too. The
default link while another live one exists is still `409 DEFAULT_LINK_REQUIRED`. Without
`with_visits`, a link with visits is `409 LINK_HAS_VISITS` as before. Audited `link.deleted`
with `slug`, `destination_url`, `with_visits` and the counts deleted.

---

## 7. Visits

### `GET /api/v1/visits`

**Implemented in M2:** `from`, `to`, `link_id`, `stage` and `classification` (both
repeatable), `webview_host`, `include_automated`, `limit` (1–200, default 50) and `cursor`.
The rest of the list below arrives with the milestone that fills its column -- location
(M3), identity and scores (M4), geofence (M6) -- and `search` and `sort` with the dashboard
(M5). The response is `{"items": [...], "next_cursor": "…" | null}`, newest first,
keyset-paginated over `(occurred_at, id)` so a page never repeats or skips a row.

`include_automated=false` excludes `crawler`, `bot`, `spam`, `spoofed` and `datacenter`.
An explicit `classification` filter overrides it.

**`audience` (ADR-0037)** -- `people` or `automated`, the Visits page's two sections; it replaces
`include_automated`, and an explicit `classification` still narrows it. `people`: every
classification but the automated ones, plus a `datacenter` visit with a `fingerprint_id` that was
classified `human` on another visit and scores within the human ceilings (bot and spoof <= 25):
`vpn_person: true`. `automated`: the rest. Raw-only, like every field no rollup is keyed on.

Filters, all optional and composable (F9.AC13):

`from`, `to`, `link_id`, `classification` (repeatable), `country_code`, `admin1`,
`city`, `asn`, `device_class`, `connection_class`, `consent_state`, `geofence_id`,
`visitor_id`, `stage`, `min_confidence_admin1`, `min_confidence_city`, `has_gps`,
`is_proxy_suspected`, `include_automated` (**default `false`**), `webview_host`,
`search`, `limit`, `cursor`, `sort`; and since M7.6 (F9.AC21) `referrer_host`, `utm_source`,
`utm_medium`, `utm_campaign` -- each an exact match on the value Sources shows, answered from
raw rows (`computed_from: "raw"`).

`include_automated` defaults to `false` so bots and crawlers do not pollute the default
view; the flag makes their exclusion explicit rather than hidden.

**As shipped in M5:** every filter above except `geofence_id`'s data (M6 fills
`matched_geofence_ids`; the filter already works). One definition
(`analytics/filters.py`) serves the list, the export and every analytics endpoint, so a
chart and the table under it cannot disagree about what a filter means. Specifics:

- **Location filters match the best-guess (advisory) fields** (`country_code` is
  case-insensitive), as the breakdowns count them (ADR-0018), so a filter selects exactly
  the visits a chart counted. Strict fields stay on every visit for what is acted on.
- `visitor_id` is the 32-character hex shown on a visit (128 bits, ADR-0006); anything else is `422`.
- `is_proxy_suspected` matches `true` or `false` only; `NULL` (not assessed) matches
  neither.
- `search` (1–100 characters) is a case-insensitive substring of the link slug or label,
  ISP, strict or advisory city, browser, OS or webview host.
- `sort` is `newest` (default) or `oldest`; the cursor follows it.
- `is_returning` is now computed: `true` when the same `visitor_id` has an earlier visit
  on any link, `null` for a visit with no `visitor_id`.

**Response item** (summary form)

```json
{
  "id": "018f…",
  "occurred_at": "2026-09-25T14:03:11.482+00:00",
  "link": { "id": "018f…", "slug": "ig-bio", "label": "Instagram bio" },
  "stage": "enriched",
  "classification": "human",
  "inferred_at": "2026-09-25T14:03:14.020+00:00",
  "bot_score": 4,
  "spoof_score": 0,
  "location": {
    "strict":   { "country_code": "IN", "admin1": "Karnataka", "admin2": null, "city": null },
    "advisory": { "country_code": "IN", "admin1": "Karnataka", "admin2": "Bangalore Urban", "city": "Bengaluru" },
    "confidence": { "country": 0.99, "admin1": 0.91, "admin2": 0.62, "city": 0.58 },
    "abstain_reason": { "city": "registry_artifact", "admin2": "below_threshold" },
    "primary_source": "rdns",
    "has_gps": false
  },
  "network": {
    "asn": 24560, "asn_org": "Bharti Airtel", "asn_type": "broadband",
    "connection_class": "broadband", "ip_prefix": "203.0.113.0/24",
    "is_datacenter": false, "is_vpn_suspected": false, "is_proxy_suspected": false
  },
  "device": {
    "class": "mobile", "os": "Android 14", "browser": "Chrome 131",
    "is_inapp_webview": true, "webview_host": "instagram",
    "screen": "1080x2400", "cpu_cores": 8, "device_memory_gb": null,
    "gpu_renderer": "Adreno (TM) 740"
  },
  "geofence": { "state": "outside", "matched": [] },
  "visitor_id": "9f2c…",
  "is_returning": false,
  "capture_mode": "client_js",
  "vpn_person": false,
  "automation": null
}
```

**Since ADR-0034** the `device` block also carries `screen_source`, `dpr`, `dpr_source`,
`model`, `model_source`, `timezone`, `timezone_source`, `languages` and `languages_source`:
the client's own value where it reported one (`"client"`), else the request's hint with its
source (`ua.instagram`, `ua.facebook`, `ua.messenger`, `ua.android`, `ua.model_table`,
`client-hints`, `accept-language`, `cf-timezone`). `capture_mode` is `client_js`,
`server_fallback`, `js_blocked` or `null` (pending, rate-limited). **Since ADR-0037**
`automation` is `{kind, name}` for an automated visit -- `ai_agent`/`crawler` with the agent's
name, `hosting`/`tor` with the network, or `bot`/`spam`/`spoofed` with the heaviest rule -- else
`null`. The detail adds `fallback`: the stored `server_hints`, every value with its source.

Note what the example shows: **strict abstained at city with reason
`registry_artifact`, while advisory still reports Bengaluru.** That is RW-1 and
F4.AC12(a) working as designed — the engine records its guess without acting on it.

### `GET /api/v1/visits/{id}`

Full detail. Adds `candidates[]` (every source, its candidate, weight,
accepted/suppressed with reason, latency — F4.AC11), `signals[]` (every fired
classification rule with weight and evidence — F5.AC2), all raw client fields,
`inference_version`, `classifier_version`, `trace_id`, and `ground_truth_label` when one
exists.

**As shipped in M3:** each candidate is
`{source, level, country_code, admin1, admin2, city, lat, lng, raw_confidence, weight,
effective_weight, accepted, suppressed_reason, evidence, latency_ms}` (DATA_MODEL 5.4).
A source that produced **no** candidate appears in `signals[]` as
`inference.source_absent` with its status and reason — together the two lists cover
every source for every visit. `inferred_at` -- **in the summary since M9**, so the list
and every other summary shape carry it too -- is `null` while the visit is still in the
inference queue (ADR-0015), not because inference failed; the dashboard then says
"Processing…" instead of "Location unknown". A `rate_limited` visit is never inferred.
`location.primary_source` names the source behind the deepest advisory value.

**As shipped in M4:** `classification`, `bot_score` and `spoof_score` are the classifier's
(ADR-0011 amendment); every fired rule is in `signals[]` with its `category` and weight.
`client.probes` is the capture page's headless probes as reported — the evidence behind
the `client.*` rules. `visitor_id` is the hex of the stable identifier; `is_datacenter`,
`is_vpn_suspected`, `is_tor` and `is_proxy_suspected` are `null` where they could not be
assessed, never a defaulted `false`.

### `GET /api/v1/visits/{id}/ip` — `owner` only

Decrypts and returns the IP for one visit.

| Status | Meaning |
|---|---|
| `200 {"ip": "…", "decrypted_at": "…"}` | **Writes an `audit_log` row naming actor and visit** (F12.AC4) |
| `403` | Not `owner` |
| `410` | `IP_PURGED` — past its TTL. Expected, not an error condition |
| `429` | Decrypt rate limit: 10/hr per admin, burst 5 |
| `500` | `INTERNAL_ERROR` with a readable detail: the ciphertext failed authentication. The wrong key, a row it was not sealed for, or tampering -- indistinguishable by design (ADR-0007). Never the address |

**As shipped in M2:** in the summary and detail shapes, fields later milestones fill --
location, scores, `visitor_id`, `is_returning`, geofence -- are present and `null` (or
`"unknown"`), never absent and never a fabricated zero (F3.AC5).
**Since M6**, `geofence.state` is `inside`, `outside`, `undetermined` or `null`. `null`
means no active geofence applied to the visit, or it is not inferred yet; it is never
reported as `outside` (ADR-0020 decision 5). `matched` lists every geofence the visit is
inside (F6.AC7). The
device block's key is `class`, as documented. The detail view adds `request.headers`: the
header set **as sanitised at capture**, with no address-bearing or credential header.
`candidates` is `[]` until M3.

### `GET /api/v1/visits/{id}/export` · `GET /api/v1/visits/export`

Per-visit data-subject export (F12.AC14), and bulk export honouring active filters as
`csv` or `ndjson`, **streamed** rather than buffered (F9.AC15). Exports contain no
plaintext IP, ever.

**`GET /api/v1/visits/{id}/export` -- built in M9 (F12.AC14).** Any admin, as the bulk
export; writes a `visit.exported` audit row. A JSON attachment,
`tracelet-visit-{id}.json`, `Cache-Control: no-store`:
`{exported_at, visit: <the detail shape above>, retention: {visit_deleted_after,
encrypted_address_deleted_after, policy_visit_days, policy_ip_days}, withheld: [..]}`.
`retention` applies the policy in force now; `encrypted_address_deleted_after` is `null` once
the ciphertext is gone. `withheld` says, in words, what is stored about the visit but not in
the file, and why: the encrypted address and the address HMAC. **Never the plaintext
address**; `visit.network.ip_prefix` is the only address-derived value. `404` for an unknown
visit.

**As shipped in M5:** the bulk export, `?format=csv|ndjson` (default `csv`) plus every
list filter and `sort`. Rows are read through a server-side cursor 500 at a time and
written as they arrive, from the export's own database session (the request's session
has already committed, ARCHITECTURE 5.8). NDJSON lines are the list's summary shape; CSV
flattens it into 42 columns (38, plus `screen_source`, `device_model`, `capture_mode` and
`vpn_person` appended since M9.2). The network prefix is the only address-derived column, as
in the list. **CSV cells that a spreadsheet would read as a formula** (`=`, `+`, `-`,
`@`, tab, carriage return) are prefixed with `'`: user agents and ISP names are
attacker-controlled.

---

## 8. Analytics

All read from nightly rollups, not raw rows (F9.AC19). **Every response includes a
`stage_mix` object** stating what it was computed over, so a chart cannot silently
mislead when enrichment coverage shifts (F9.AC20).

| Method | Path | Returns |
|---|---|---|
| `GET` | `/api/v1/analytics/summary` | KPIs with period-over-period deltas (F9.AC2) |
| `GET` | `/api/v1/analytics/timeseries` | `?metric=&bucket=hour\|day&split_by=` (F9.AC3) |
| `GET` | `/api/v1/analytics/breakdown` | `?dimension=country\|admin1\|city\|asn\|isp\|device_class\|browser\|os\|screen\|connection_class\|classification` (F9.AC4) |
| `GET` | `/api/v1/analytics/geo` | Choropleth counts + clustered points (F9.AC5) |
| `GET` | `/api/v1/analytics/calendar` | Daily counts for the heatmap (F9.AC6) |
| `GET` | `/api/v1/analytics/source-flow` | Sankey nodes and links: source → emitted level (F9.AC7) |
| `GET` | `/api/v1/analytics/funnel` | requests → server → enriched → consented → notified (F9.AC8) |
| `GET` | `/api/v1/analytics/confidence` | Confidence histograms per level (F9.AC9) |
| `GET` | `/api/v1/analytics/signals` | Bot-signal firing frequency, ranked (F9.AC11) |
| `GET` | `/api/v1/analytics/accuracy` | Current precision and coverage per level, **with `label_count`** (F9.AC10) |
| `GET` | `/api/v1/analytics/visitor/{visitor_id}` | Every visit for one visitor, with location drift (F9.AC12) |
| `GET` | `/api/v1/analytics/returning` | New and returning visitors per day, weekly cohorts, time to return (F9.AC22) — M7.6 |
| `GET` | `/api/v1/analytics/carriers` | Carrier families and mobile vs broadband per best-guess state (F9.AC23) — M7.6 |
| `GET` | `/api/v1/analytics/capture-quality` | Enriched, server-only and consented by app medium, and the enriched share per day (F9.AC24) — M7.6 |

`/analytics/accuracy` always returns `label_count` alongside every metric. A precision
figure computed over 30 labels is not the same claim as one computed over 3000, and the
API must not let a caller forget that (RISKS R9).

### 8.1 As shipped in M5 (ADR-0016)

Every endpoint takes **the visit list's filters** (section 7) and the window `from`/`to`
(default: the last 30 local days, today included; at most 800 days). Every response has
a `meta` block:

```json
{
  "start": "2026-09-03T00:00:00+05:30",
  "end": "2026-10-03T00:00:00+05:30",
  "reporting_tz": "Asia/Kolkata",
  "computed_from": "rollup",
  "refreshed_at": "2026-10-02T12:05:00Z",
  "stage_mix": { "total": 412, "server": 3, "enriched": 301, "server_only": 96, "rate_limited": 12 }
}
```

`computed_from` is `rollup` when every filter set is a rollup dimension, the window is on
bucket boundaries in the reporting timezone, and every day in it has been built;
otherwise `raw`. Both paths use one projection, and a parity test asserts they return
identical figures. `refreshed_at` is the oldest refresh among the days read (rollup) or
the request time (raw).

**Conventions.** Rate-limited requests appear in `stage_mix` and the funnel's first step
and nowhere else. Location is the best guess (advisory, ADR-0018); a visit no source
could place is counted, under `unknown`, `abstained` or the key `''`, never dropped. Map
points are consented GPS or the best-guess city. `/accuracy` and `/source-flow` still
measure strict: what the engine was willing to state. A figure the system cannot produce yet is
`null` with a `reason`.

| Path | Parameters | Shape |
|---|---|---|
| `/summary` | — | `kpis[]`: `{key, unit: count\|ratio, value, previous, change, reason}` for `visits`, `unique_visitors`, `human_share`, `bot_share`, `consent_grant_rate`, `geofence_hit_rate`, `enrichment_completion_rate`; `previous_start`. The previous period is the equal-length window before. `change` is relative for counts, percentage points for ratios. Shares are over every classification whatever the filter. `unique_visitors` is raw and `null` (`past_visit_retention`) beyond retention |
| `/timeseries` | `bucket=day\|hour`, `split_by=none\|classification\|device_class\|connection_class\|country\|admin1\|link`, `metric=visits\|consented` | `buckets[]` (local bucket starts, zero-filled), `series[]` `{key, label, values[]}`; at most 7 keys plus `other`. Hourly windows ≤ 31 days |
| `/breakdown` | `dimension=country\|admin1\|city\|asn\|isp\|device_class\|browser\|app_medium\|os\|screen\|connection_class\|classification`, and since M7.6 `referrer_host\|utm_source\|utm_medium\|utm_campaign`, `limit` 1–100 (20) | `total`, `rows[]` `{key, count, share}`, `unknown`, `other`. `admin1`/`city` keys are qualified (`IN\|Karnataka`). For the four source dimensions `unknown` is the visits with no referrer or no tag, which the page shows as **None** |
| `/geo` | `cell_degrees` 0.01–10 (0.25) | `countries[]`, `admin1[]`, `abstained`, `points[]` `{lat, lng, count}` clustered on a grid server-side, `points_computed_from: "raw"`, `points_truncated` (over 2000 clusters) |
| `/calendar` | — | `days[]` `{day, count}`, every day in the window |
| `/source-flow` | — | `sources[]`, `levels[]`, `links[]` `{source, target, value}`; `visits` = inferred visits in scope |
| `/funnel` | — | `steps[]` `{step, count, reason}`: requests, captured, enriched, consented, notified. **`notified` is `null`, reason `notifications_not_built`, until M6** |
| `/confidence` | — | `levels[]` `{level, bins[10], unscored}` |
| `/signals` | — | `visits`, `rows[]` `{rule_id, category, count, share}`; categories bot, spoof, spam, network |
| `/accuracy` | — | `inferred`, `settings_version`, `inference_version`, `population` (`network_only`), `levels[]` `{level, label_count, precision, precision_ci95, coverage, coverage_ci95, advisory_accuracy, advisory_ci95, emission_rate, reason}`. **Since M8** a replay over the labelled visits in scope (section 11); with no label at a level, `label_count` is 0 and the figures `null` with reason `no_ground_truth_labels`. `emission_rate` is how often strict answered over every inferred visit in scope, explicitly not accuracy |
| `/returning` | `weeks` 1–12 (8) | Raw only. `since` (the oldest visit kept: nothing earlier can be known), `unidentified` (visits in scope with no `visitor_id`), `days[]` `{day, new, returning}` (visitors per local day; *new* = first visit to that link among the visits kept), `cohorts[]` `{week, size, returned[]}` (`week` the local Monday of the first visit, `returned[k]` how many of the cohort visited again in week *k* after, `null` for a week not yet reached), `return_after[]` `{band, count}` with bands `under_1h`, `1h_1d`, `1d_7d`, `7d_30d`, `over_30d` (time from a visitor's first visit to their second, per link) |
| `/carriers` | `limit` 1–50 (20) | `states[]` `{key, visits, confidence, families: {jio, airtel, vi, bsnl, other}, mobile, broadband, other_network}`, busiest first; `key` qualified (`IN\|Karnataka`) and the **best guess** (ADR-0018), `confidence` the mean of its state confidence; `unplaced` (visits with no best-guess state). Families from `asn_classes.json` `families` |
| `/capture-quality` | — | `apps[]` `{key, captured, enriched, server_only, pending, consented}`, busiest first (`key` the webview host app, or `browser`); `buckets[]` (local days) and `series[]` `{key, enriched_share[]}` for the five busiest, a share `null` on a day with no visit from that app |
| `/visitor/{visitor_id}` | — | `visit_count`, `first_seen`, `last_seen`, `visits[]` (summary shape, oldest first, at most 500, `truncated`), `drift[]` `{at, from_visit, to_visit, location_changed[], distance_km, device_changed[], network_changed}`. Drift compares advisory location, labelled as such |

---

## 9. Geofences

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/geofences` | any | List, geometry as GeoJSON, with `matches_7d` |
| `POST` | `/api/v1/geofences` | owner | Create |
| `GET`/`PATCH`/`DELETE` | `/api/v1/geofences/{id}` | any / owner / owner | |
| `GET` | `/api/v1/geofences/regions` | any | Every country and first-order division a region geofence can name (ADR-0020) |
| `GET` | `/api/v1/geofences/places` | any | A country's cities and towns by population tier, for the editor's map |
| `POST` | `/api/v1/geofences/test` | any | A coordinate → each geofence's result, **creates no visit** (F6.AC10) |
| `POST` | `/api/v1/geofences/import` | owner | GeoJSON `FeatureCollection` (F6.AC9) |
| `GET` | `/api/v1/geofences/export` | any | The same `FeatureCollection` format, so an export re-imports unchanged |

Every write is owner-only and writes an `audit_log` row (CLAUDE.md invariant 9):
`geofence.created`, `geofence.updated` (with the fields that changed, old and new),
`geofence.deleted`, `geofence.imported` (with the count).

**Three shapes** (ADR-0020). The body names one with `shape_kind` and carries only that
shape's fields:

```json
{ "name": "Karnataka", "shape_kind": "region", "region_keys": ["IN|Karnataka"],
  "priority": 10, "is_active": true, "notify_priority": "high", "link_ids": null }

{ "name": "Home 2km", "shape_kind": "circle",
  "center": { "lat": 12.9716, "lng": 77.5946 }, "radius_m": 2000,
  "priority": 100, "is_active": true, "notify_priority": "high", "link_ids": null }

{ "name": "Office campus", "shape_kind": "polygon",
  "geometry": { "type": "Polygon", "coordinates": [[[77.60, 12.97], [77.61, 12.97], [77.61, 12.98], [77.60, 12.97]]] },
  "priority": 20, "is_active": true, "notify_priority": "normal", "link_ids": ["…"] }
```

- `name` 1 to 100 characters, `description` optional. `priority` an integer, higher wins on
  overlap (F6.AC7); default 0. `notify_priority` `high`, `normal` or `silent`, default
  `high`; it is combined with the link's `notify_policy.inside`, the less urgent winning
  (SPEC §11 row 18). `link_ids` `null` for every link, or a non-empty list of existing links.
- **region:** 1 to 1000 keys. A key is a country, `IN`, or a division qualified by its
  country, `IN|Karnataka`, spelled exactly as `/geofences/regions` lists it. Matched on the
  strict country and strict state only, never on advisory fields.
- **circle:** `radius_m` from 50 to 1 000 000. Stored buffered as a 64-sided polygon; the
  centre and radius are kept, so the circle edits as a circle.
- **polygon:** a GeoJSON `Polygon` in longitude, latitude order (RFC 7946), holes allowed,
  each ring closed, at most 2000 points in all.
- `PATCH` takes any subset. Changing `shape_kind` requires that shape's fields too.

**Response** — the body above plus `id`, `geometry` for a circle as well (the buffered
polygon, for drawing), `unknown_region_keys` (keys no longer in the catalogue, for example
after a GeoNames rename; flagged, never silently dropped), `matches_7d` (visits inside it in
the last 7 days), `created_by`, `created_at`, `updated_at`.

**Errors** (`422`, field-level): `GEOFENCE_INVALID_GEOMETRY` for a self-intersecting or
otherwise invalid ring, carrying PostGIS's reason as the message and the offending point as
the field error's `location: {lat, lng}` (§12), so the editor can mark it on the map; `GEOFENCE_TOO_MANY_VERTICES` above 2000
(F6.AC4); `GEOFENCE_UNKNOWN_REGION` for a key the catalogue does not list, addressed as
`region_keys.{i}`; `UNKNOWN_LINK` for a `link_ids` entry that is not a link. In a `PATCH`,
`NOT_FOR_SHAPE` names a field that belongs to another shape and `REQUIRED` one the shape
needs. A circle's centre or radius may change alone. A key that
becomes unknown *later* is kept and reported in `unknown_region_keys`.

### `GET /api/v1/geofences/regions`

```json
{
  "countries": [{ "key": "IN" }],
  "divisions": [{ "key": "IN|Karnataka", "code": "IN.19", "country": "IN", "name": "Karnataka" }]
}
```

Built from the GeoNames admin1 table the engine names states from, so every key is
spelled as a strict state is. `code` is the GeoNames admin1 code the map's outlines carry
(a country's boundary tier, `/geo/<version>/c/IN.json`, ADR-0041), which is how a clicked
outline becomes a key; a division with no outline (about 13 %) is still listed and can be
picked from the list. Countries are the ISO
codes the table covers; their names are the browser's (`Intl.DisplayNames`), because the API
has no country-name table and matching needs none. `503 GEO_DB_UNAVAILABLE` until the
GeoNames admin1 file is installed, and creating a region geofence fails the same way.
`Cache-Control: private, max-age=3600`; it changes only with a geo-database update (M7).

### `GET /api/v1/geofences/places?country=IN`

The country's cities and towns of 50,000 people or more, largest first, for the editor's map
(DESIGN §16): `{country, places: [{name, admin1, lat, lng, population, tier}]}`. From the
GeoNames table the engine names cities from, so a name is spelled as a strict city is. `tier`
is a population band, the same for every country (owner decision 2026-10-06): `metro` 4M+,
`tier1` 1M+, `tier2` 300k+, `tier3` 50k+. Populations are GeoNames' city-proper figures.
`country` must be an upper-case ISO code (`422` otherwise); `503 GEO_DB_UNAVAILABLE` until
GeoNames is installed. `Cache-Control: private, max-age=3600`.

### `POST /api/v1/geofences/test`

`{lat, lng}` → the coordinate is treated as a consented GPS fix: it is the geopoint, and
its country and state are named from GeoNames, as S1's are (F4.AC5).

```json
{
  "placed": { "country_code": "IN", "admin1": "Karnataka" },
  "state": "inside",
  "results": [
    { "geofence_id": "…", "name": "Karnataka", "result": "inside", "reason": null },
    { "geofence_id": "…", "name": "Office campus", "result": "outside", "reason": null }
  ]
}
```

Only active geofences are tested, for every link. `state` combines them as a visit's
would (ADR-0020 decision 5), `null` with no active geofence. `reason` explains an
`undetermined` result, for example `no_strict_admin1` for a coordinate GeoNames cannot
place in a state.

### Import and export

A `FeatureCollection`. A polygon is a `Polygon` feature; a circle is a `Point` feature with
`properties.radius_m`; a region is a feature with `geometry: null` and
`properties.region_keys`. Every other field is a property (`name`, `description`,
`priority`, `is_active`, `notify_priority`, `link_ids`). Import is **all or nothing**: one
invalid feature fails the request with field-level errors addressed as
`features.3.geometry`, and nothing is saved. Up to 200 features, inside the 1 MiB body cap.
Imported geofences are new; `id` properties are ignored. The export is served as `application/geo+json` with
`Content-Disposition: attachment; filename="geofences.geojson"`; import writes one
`geofence.imported` audit row with the count and names.

### Evaluation (ADR-0015, ADR-0020)

Geofences are evaluated inside the inference job's transaction, never on the capture path:
a visit's `geofence_state` and `matched_geofence_ids` change only when it is inferred.
Editing a geofence does not re-evaluate past visits; `matches_7d` counts what was recorded.

---

## 9a. Notifications (M6, F7)

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/notifications/settings` | any | Whether Telegram is configured, quiet hours, and (M7.5) the alert types |
| `PATCH` | `/api/v1/notifications/settings` | owner | Change quiet hours (F7.AC9) and/or the alert types (F7.AC15). Each key changed is audited as `settings.changed`, old and new |

```json
{
  "telegram": { "bot_token_set": true, "chat_id_set": true, "chat_verified": true },
  "quiet_hours": { "enabled": true, "start": "23:00", "end": "07:00", "timezone": "Asia/Kolkata", "active_now": false },
  "alert_types": {
    "digest": { "enabled": false, "at": "09:00" },
    "spike": { "enabled": false, "floor": 10, "k": 3.0 },
    "new_place": { "enabled": false },
    "returning": { "enabled": false, "after_days": 7 }
  }
}
```

The bot token and the owner chat id are secrets and deployment facts: they stay in the
environment (`TRACELET_TELEGRAM_BOT_TOKEN`, `TRACELET_TELEGRAM_OWNER_CHAT_ID`; F12.AC3), and
this API says only whether they are set. `chat_verified` is whether an admin has verified
that chat through the bot (F8.AC7). `PATCH` takes `{quiet_hours?: {enabled, start, end,
timezone}, alert_types?: {digest, spike, new_place, returning}}`, at least one of the two; each
alert type is given whole. `at` is `HH:MM` in the reporting timezone, `floor` 1–1000, `k`
1.5–20, `after_days` 1–90; anything else is a 422. For quiet hours: times `HH:MM`, a window whose end is before its start crosses midnight, the
timezone an IANA name. Quiet hours hold `normal` alerts until the window closes; `high`
alerts are never held.

**What is sent, and when** (SPEC §11 rows 17 and 18, ADR-0020 decision 7). A visit is
evaluated when it is inferred; if it is `human` (never otherwise, CLAUDE.md invariant 6)
its alert is queued in the same transaction (F7.AC5), at a priority resolved from the
link's `notify_policy` and the deciding geofence:

| Visit's geofence state | Priority | Message headline |
|---|---|---|
| `inside` | the less urgent of the link's `inside` and the highest-priority matching geofence's `notify_priority` | "Inside *geofence name*" |
| `outside` | the link's `outside` | "New visitor, outside your geofences" |
| `undetermined` | the link's `undetermined` | "New visitor *in the confirmed place*, not checked against *the undecided geofences*: *why*" -- e.g. "…not checked against Campus: a circle or polygon needs a precise location, which this visit did not share" (SPEC §11 row 39; was "Location not confirmed"). The payload's `undecided` lists `{name, reason}` for each; an older payload without it reads "…not checked against your geofences" |
| `null` (no geofence applies) | the link's `outside` | "New visitor" |

The body (F7.AC4): link, time, **Where** -- the strict place with the confidence of its own
deepest level ("Karnataka, IN (confirmed, 91 % at state)"), or the best guess when nothing is
strict -- then, where strict stopped above the city, **Best guess** with every level below it
and the deepest one's confidence ("Bengaluru (42 % at city)", or "Koppa, Karnataka (16 % at
city)" when only the country is strict; E91), device, network, classification, and a link to
the visit.

`silent` queues nothing. At most one alert per link and visitor per local day in the
reporting timezone (F7.AC2), with one upgrade: if that alert was `normal`, a later visit that
resolves to `high` (a confirmed inside) still queues one, once (SPEC §11 row 20). And one
confirmation: if that alert was a `normal` "Location not confirmed", a later visit confirmed
`outside` still queues one, once, unless a `high` alert has already been queued that day
(row 21). Otherwise later visits that day queue nothing, whatever their state.
The message lists the time, the link, the strict location with its confidence (or the best
guess, marked so, where strict abstained), device and browser, connection class, ASN and
ISP, the classification with its bot score, and a link to the visit (F7.AC4).

**The M7.5 alert types** (SPEC F7.AC10–F7.AC15, row 27), each off until an owner switches it on:

| Type | Kind | When | Message |
|---|---|---|---|
| Daily digest | `telegram.digest` | Once a local day at `at`, about the day before | "Yesterday on Tracelet": visits, human visits and share, top three states (*best guess*) and links by human visits, dead letters now |
| Volume spike | `telegram.spike` | Checked every 5 min; at most once per link per local hour | "Busy link": the link, human visits in the last 60 min, and the 7-day median for those 60 minutes |
| New place | `telegram.new_place` | Inference, human visit, strict country or state new to the link | A line on the visit's alert -- "First visit from Karnataka on this link" -- or, if the day's alert had already gone out, a message of its own |
| Returning visitor | `telegram.returning` | Inference, human visit, the visitor's last human visit to the link more than `after_days` ago | A line on the visit's alert -- "Back after 12 days" -- or, as above, a message of its own |

The delivery log (`GET /health/outbox`) lists them with their `kind`; `visit_id` and
`link_label` are `null` for a digest.


---

## 10. System health and operations

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/health/system` | any | CPU %, RAM, swap, disk, load, uptime, DB size (F10.AC1). No temperature since SPEC §11 row 40 |
| `GET` | `/api/v1/health/databases` | any | Each geo database: version, dates, size, sha256, staleness verdict (F10.AC3) |
| `POST` | `/api/v1/health/databases/{name}/update` | owner | `202` job. Streams, verifies, atomic swap. Failure leaves the previous version serving (F10.AC4) |
| `PATCH` | `/api/v1/health/databases/{name}` | owner | `{auto_update}`: whether the scheduler updates it (SPEC §11 row 24). **M7** |
| `POST` | `/api/v1/health/databases/check` | owner | Check every database for a newer release now; no download. **M7** |
| `GET` | `/api/v1/health/inference` | any | Active settings version: source toggles, weights, thresholds |
| `PATCH` | `/api/v1/health/inference` | owner | Creates a **new version**; old versions retained for rollback (F4.AC14) |
| `POST` | `/api/v1/health/inference/rollback/{version}` | owner | Reactivate an earlier version |
| `GET` | `/api/v1/health/inference/flow` | any | Flow-diagram model: levels, order, enabled state, optional `?sample_visit_id=` to overlay what actually fired (F10.AC8) |
| `GET`/`PATCH` | `/api/v1/health/retention` | any / owner | Retention periods (F10.AC12) |
| `POST` | `/api/v1/health/retention/preview` | owner | **Dry run: exact counts that would be deleted, deletes nothing** |
| `POST` | `/api/v1/health/retention/purge` | owner | `202` job. Batched, transactional, audit-logged with real counts |
| `GET` | `/api/v1/health/backups` | any | List with status, size, checksum, last restore-verify result |
| `POST` | `/api/v1/health/backups` | owner | `202` manual backup |
| `GET` | `/api/v1/health/backups/{id}/download` | owner | Streamed. **The only off-VM path** (F12.AC11) |
| `POST` | `/api/v1/health/backups/{id}/verify-restore` | owner | `202`. Restores into a scratch schema and asserts row counts (F12.AC10) |
| `GET` | `/api/v1/health/outbox` | any | Counts (`pending`, `in_flight`, `failed`, `dead`, and `held` by quiet hours) and the delivery log, newest first; `?status=`, `limit` (≤ 100), `cursor` (F10.AC13). **As built in M6** |
| `POST` | `/api/v1/health/outbox/{id}/retry` | owner | Requeue a dead letter with fresh attempts; `409 OUTBOX_NOT_DEAD` otherwise; audited `outbox.retried`. **M6** |
| `POST` | `/api/v1/health/telegram/test` | owner | Send a test message now, not through the outbox (F7.AC8): `{delivered_at, message_id}`, or `502 TELEGRAM_DELIVERY_FAILED` with Telegram's own reason, never the token. **M6** |
| `GET` | `/api/v1/health/degradation` | any | Active degradation conditions for the banner (F10.AC14) |
| `GET`/`PATCH` | `/api/v1/health/ratelimits` | any / owner | Limits, editable without redeployment (F11.AC9) |

`/health/retention/preview` exists because a purge is irreversible. **The UI must call
preview before purge**; the API does not enforce ordering, but the dashboard does and
the audit log records both.

### System health — as built in M7 (F10.AC1–AC4, F10.AC14, F11.AC9)

`GET /system` returns `{scope, scope_reason, sampled_at, cpu: {percent, count, load}, memory,
swap, disk, uptime_seconds, database_bytes, poll_seconds}`. `memory`, `swap` and
`disk` are `{used, total, percent, warn_percent, state: "ok"|"warn"|"critical"}` (bytes);
`disk` also has `path`, the backups volume, which lives on the host's disk. `scope` is
`host` when the host's `/proc` is mounted at `/host/proc` (F10.AC15) and `container` -- with
the reason -- when it is not, so a figure is never passed off as the host's. `cpu.percent` is
measured over a quarter of a second. `temperature` was removed (F10.AC2 withdrawn, SPEC §11
row 40): no host it runs on exposes a sensor, so it only ever said `null`.
Thresholds come from `TRACELET_DISK_WARN_PERCENT` (85), `_DISK_CRITICAL_PERCENT` (95),
`_MEMORY_WARN_PERCENT` (90) and `_SWAP_WARN_PERCENT` (50).

`GET /databases` returns `{databases[]}`, one per catalogue entry whether or not it was ever
installed: `{name, kind, feeds, attribution, configured, auto_update, staleness_days, stale,
state, progress, age_days, installed, latest, last_attempt, check_error, checked_at}`.
`installed` is `{version, released_at, installed_at, size_bytes, sha256}` or `null`; `latest` is
what the last release check found, `{version, released_at}` or `null`.

`state` (SPEC §11 row 24) is one of, in this order of precedence: `updating` (an attempt in
flight; `progress` is `{phase, percent}` -- `percent` may be `null` while downloading from a
vendor that sends no length), `update_failed` (the newest attempt failed; the installed copy
keeps serving; `last_attempt.error` says why), `unable_to_update` (no credentials, or the last
release check could not reach the vendor: `check_error`), `not_installed`, `update_available`
(the check found a newer release, or -- for a database that cannot be checked -- its refresh
schedule says it is due), `up_to_date`. `stale` is separately true when the installed copy is
older than its staleness threshold; it raises the degradation banner.

`POST /databases/{name}/update` (owner) **asks the vendor first** (SPEC §11 row 26): if
nothing is newer than the installed copy it downloads nothing and answers `200 {name, status:
"up_to_date"}`; otherwise it starts the install and answers `202 {name, status: "started"}`. It
downloads without asking when the database is not installed, its file is missing, it is never
checked (IP2Location), the check fails, or the dates cannot be compared. `?force=true` is
**Download again**: no check, always `202`. Either way, whatever `auto_update` says. `404` for
an unknown name, `409 LIFECYCLE_JOB_RUNNING` while it is updating; audited
`geodb.update_requested` with `force` and the outcome.
`PATCH /databases/{name}` (owner) takes `{auto_update}` and returns the database; audited
`geodb.toggled` with the old and new value. `POST /databases/check` (owner) runs the release
check for every database now and returns `{databases[]}`; the six-hourly update job runs it
too. The check is a HEAD request for the vendor's `Last-Modified` (DB-IP: whether this month's
edition is published); IP2Location is never checked over the network, because its URL is
metered per token. **The scheduler trusts a successful check** made in the last 12 hours: it
downloads a checked database only when the check found a newer release; the refresh period
applies to IP2Location, to a failed or old check, and when the dates cannot be compared.

`GET /degradation` returns `{conditions[], checked_at}`, most severe first. Each condition is
`{key, severity: "critical"|"warning"|"notice", title, detail, still_works}`. Keys: `shedding`
(capture is being shed on memory pressure, F15.AC6), `disk`,
`swap`, `backups` (not set up, failed, or none in 36 h), `restore` (failed, or none passed in
35 days), `download` (notice: no backup downloaded within the reminder period), `outbox`
(dead letters), `breaker:<name>` (an open circuit breaker), `geodb:<name>` (a configured
database stale or missing). Read from shared state, so both workers agree.

`GET /ratelimits` returns `{limits[], applies_within_seconds: 30}`; each limit is `{name,
group: "capture"|"admin"|"outbound", label, description, per_period, period_seconds, burst,
default: {per_period, period_seconds, burst}, overridden, ceiling_per_second}`. `PATCH
/ratelimits` (owner) takes `{limits: {<name>: {per_period, period_seconds, burst} | null}}`:
`null`, or a value equal to the default, removes the override; names left out are unchanged.
Any refused entry -- an unknown name, a value out of range, or an outbound limit above its
third party's terms -- is `422` with one field error per entry, and nothing is saved.
Audited `settings.changed` with the old and new overrides; this worker applies it at once and
the other within 30 seconds.

### Retention — as built in M7 (F10.AC12, F12.AC7–AC8)

`GET /retention` returns `{policy: {visit_days, ip_days, audit_days}, delivered_alerts_days:
30, rollups: "kept forever", updated_at, purge_running, last_purge}`. `last_purge` is the
newest `retention.purged` audit row: `{at, trigger: "manual"|"scheduled", counts, by}`.
`purge_running` is read from PostgreSQL's lock table, so it is true whichever worker runs it.

`PATCH /retention` takes **all three** periods: `visit_days` 8–3650 (rollups re-settle the
last 7 days), `ip_days` 1–`visit_days`, `audit_days` 1–3650; anything else is `422`. A changed
`ip_days` also re-dates the IP expiry of every visit still holding one. Audited
`retention.changed` with `from` and `to`. Nothing is deleted by a `PATCH`.

`POST /retention/preview` returns `{as_of, policy, cutoffs: {visits, ip, audit, outbox},
counts: {visits, visit_candidates, ip_addresses, audit_rows, delivered_alerts}}` and deletes
nothing; it is audited `retention.previewed` with the counts. `ip_addresses` counts only
visits that are being kept -- a visit about to be deleted is counted once, as a visit.

`POST /retention/purge` takes `{as_of, policy}` **exactly as the preview returned them**, and
deletes against the cutoffs derived from them, so its counts equal the preview's. It is
`409 RETENTION_PREVIEW_STALE` if `as_of` is over 15 minutes old or the policy has changed,
and `409 LIFECYCLE_JOB_RUNNING` if a purge holds the lock. Otherwise `202 {as_of, status:
"started"}`; the purge runs as `tracelet_maint` in batches of 1 000, and its result is the
`retention.purged` audit row (`trigger`, `as_of`, `policy`, `cutoffs`, `counts`,
`duration_ms`), shown as `last_purge`. The scheduled purges -- every night an hour before the
backup, and the IP purge every 10 minutes -- may take some of the previewed rows first; the
manual purge then reports the fewer it deleted.

### Backups — as built in M7 (F10.AC11, F12.AC9–AC12, ADR-0022)

`GET /backups` returns `{backups[], last_restore_check, backup_running,
restore_check_running, download}`, newest first (up to 60). Each backup is `{id, kind:
"scheduled"|"manual", status: "running"|"ok"|"failed"|"pruned", file_name, size_bytes, sha256,
tables, rows, error, started_at, finished_at, last_downloaded_at, last_restore_check}`, where
`tables` and `rows` come from the counts taken in the dump's own snapshot, and
`last_restore_check` is that backup's newest check `{id, backup_id, kind, status:
"running"|"passed"|"failed", mismatches, error, started_at, finished_at}`. `mismatches` maps a
table to `{expected, restored}`. `download` is `{last_downloaded_at, reminder_days, overdue}`:
overdue when nothing has been downloaded within `TRACELET_BACKUP_DOWNLOAD_REMINDER_DAYS`, the
only off-machine copy being the download (RISKS R11).

`POST /backups` (owner) is `202 {id, status: "started"}`, or `409 LIFECYCLE_JOB_RUNNING`;
audited `backup.requested`. The dump is written as `.partial` and renamed only when complete
and checksummed; then rotation keeps the newest of each of the last 7 local days and 4 ISO
weeks, and always the newest, and marks the rest `pruned` (their files deleted, rows kept).

`GET /backups/{id}/download` (owner) streams the file as `tracelet-<file_name>`, with the
checksum in `X-Content-SHA256`; audited `backup.downloaded`. `409 BACKUP_UNAVAILABLE` for a
backup without a file.

`POST /backups/{id}/verify-restore` (owner) is `202 {id: <restore check id>}`: the backup is
restored into the scratch database `tracelet_verify` and passes only if **every table's count
equals** the backup's. Audited `backup.restore_check_requested`. `409 BACKUP_UNAVAILABLE` for a
backup that is not `ok`, `409 LIFECYCLE_JOB_RUNNING` if a check is running. Without the
one-time `tl db-setup`, the check fails with that step named in `error`.

The scheduler runs the backup nightly at `TRACELET_BACKUP_HOUR` (local; 3 by default), retrying
a failure up to three times that night, and the restore check monthly, on the 1st, an hour
later, on the newest `ok` backup.

### `/api/v1/health/inference` — as shipped in M3

`GET` returns `{engine_revision, active_version, inference_version, settings, versions[]}`,
where `inference_version` is exactly what a visit inferred now will be stamped with
(`m3.1+s2`), and `versions[]` lists every retained version with `is_active`, `note`,
`created_at` and `created_by`. The first read seeds version 1 from the built-in defaults.

`PATCH` takes `{settings, note?}` where **`settings` is the complete object**, not a
fragment: it becomes the next version as a whole, so a version always means one exact,
reviewable configuration. Validation is total — a threshold of `1.7` is a `422` and
nothing is saved. `POST /rollback/{version}` reactivates an existing version (`404` if
there is none; rolling back to the active version is a no-op and writes no audit row).
Both writes are owner-only and record `inference.settings_changed` (with the dotted paths
that changed) or `inference.settings_rolled_back`. `/flow` is M7's (F10.AC8), below. Since M4 the settings object also has a `classifier` section: per-rule
`weights`, the bot/spoof/spam thresholds, the human ceilings, and the collision, gateway,
rate and impossible-travel parameters — changed and rolled back exactly like the rest.


### `/api/v1/health/inference/flow` — as built in M7 (F10.AC8)

`GET /flow` returns `{inference_version, stages, families, sources, rules, levels, sample}`.
`stages` is the pipeline in order: `capture`, `sources`, `suppression`, `consensus`,
`classification`, `geofence`, `alert`. `sources` lists S1–S9 and S11 in their order, each
`{source, code, label, family, order, enabled, timeout_ms, priors}` under the **active**
settings, so a toggle shows at once; `families` groups them (`client`, `database`,
`network`, `edge`, `context`); `rules` are the suppression rules with a sentence each;
`levels` are the four levels with their strict thresholds.

With `?sample_visit_id=`, `sample` is what inference **recorded** for that visit --
nothing is recomputed: `{visit_id, inference_version, classification, geo_source_primary,
geofence_state, sources[], levels[], rules_fired, alert}`. Each source is `{source, status,
reason, candidates[]}` with `status` `fired` (a candidate was accepted), `suppressed`
(every candidate was, `reason` naming the rule), `disabled`, `unavailable` or `empty` (as
inference recorded the absence, with its reason), or `silent` (nothing recorded). Each level
is `{level, strict, advisory, confidence, abstain_reason}`. `alert` is the visit's first
queued alert `{priority, status, upgrade}`, or `null`. `inference_version` may differ from
the active one: the overlay shows the settings the visit was inferred under. `404` for an
unknown visit.
---

## 10a. Annotations and saved views (M7.7, F9.AC25, F9.AC26)

Admin-entered data only (SPEC §11 row 29). Role rules follow F8.AC12 as amended: these are
the two places an analyst writes, and only their own.

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/annotations` | any | Notes in a window: `from`, `to` (default the last 30 local days) and `link_id` (that link's notes **and** every-link notes; without it, all). At most 500, oldest first. Each: `{id, at, text, link_id, link_label, author: {id, name} \| null, mine, created_at, updated_at}` |
| `POST` | `/api/v1/annotations` | any | `{at, text, link_id?}` → `201` the note. `text` 1–200 characters after trimming |
| `PATCH` | `/api/v1/annotations/{id}` | the author | `{at?, text?, link_id?}` (`link_id: null` makes it every-link). Someone else's note: `403 NOT_AUTHOR` |
| `DELETE` | `/api/v1/annotations/{id}` | the author, or an owner | `204`. Audited `annotation.deleted` with the text. An analyst deleting someone else's: `403 NOT_AUTHOR` |
| `GET` | `/api/v1/saved-views` | any | The caller's own views, by name |
| `POST` | `/api/v1/saved-views` | any | `{name, path, query}` → `201`. `409 SAVED_VIEW_EXISTS` for a name the caller already uses; `409 SAVED_VIEW_LIMIT` at 50 |
| `PATCH` | `/api/v1/saved-views/{id}` | its admin | `{name?, query?}`; another admin's view is `404`, as if it did not exist |
| `DELETE` | `/api/v1/saved-views/{id}` | its admin | `204`; another admin's is `404` |

`path` is one of `/`, `/visits`, `/geography`, `/breakdowns`, `/sources`, `/returning`,
`/compare`, `/links`, `/links/{slug}`; `query` the URL search string without `?`, at most 2000
characters. A saved view never reaches the server as a filter: the dashboard opens it as the
URL it was.

**Compare (F9.AC27) and the link builder (F1.AC12) add no endpoint.** Compare sends the
existing analytics requests once per side; the builder appends `utm_*` keys to
`/r/{slug}` and draws the QR code in the browser (ADR-0023).

---

## 11. Ground truth and accuracy

**Built in M8** (ADR-0024, SPEC §11 row 30, F4.AC13, F4.AC15, F4.AC17, F9.AC10). A label is
truth beside a visit; it never changes the visit's inference. Accuracy is a **replay** of the
consensus over each labelled visit's stored candidates, so any retained settings version can
be scored -- not only the one each visit was inferred under.

| Method | Path | Role | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/ground-truth` | any | Every label, newest first (at most 1000), each with the engine's **recorded** answer beside it |
| `POST` | `/api/v1/ground-truth` | owner | Label a visit (F4.AC15). Audited `ground_truth.labelled` |
| `PATCH` | `/api/v1/ground-truth/{id}` | owner | Change a label. Audited `ground_truth.updated`, old and new |
| `DELETE` | `/api/v1/ground-truth/{id}` | owner | `204`. Audited `ground_truth.deleted`, with the truth it held |
| `GET` | `/api/v1/ground-truth/queue` | any | Visits worth labelling: `order=conflict` (default) or `recent`, `link_id`, `limit` 1–100 (20) |
| `GET` | `/api/v1/ground-truth/metrics` | any | The full report, replayed under `settings_version` (default: the active one) |
| `GET` | `/api/v1/ground-truth/runs` | any | Recorded measurements, newest first (at most 200), without `metrics` |
| `GET` | `/api/v1/ground-truth/runs/{id}` | any | One run, with its `metrics` |
| `POST` | `/api/v1/ground-truth/runs` | owner | `{note?}` → `201`: score the active version now and record it (`origin: dashboard`) |

**A label** (`POST` body; `PATCH` takes any subset except `visit_id`):

```json
{
  "visit_id": "0192…", "cant_tell": false,
  "country_code": "IN", "admin1": "Karnataka", "admin2": null, "city": "Bengaluru",
  "use_gps": null,
  "connection_kind": "mobile_data", "vpn_used": false, "network": "jio",
  "notes": "Phone, Indiranagar"
}
```

- `cant_tell: true` takes no place. Otherwise `country_code` is required, and the truth may
  stop at any level: `admin1` needs a country, `admin2` and `city` need `admin1`.
  `country_code|admin1` must be a key `/geofences/regions` lists (the GeoNames spelling the
  engine uses). `admin2` and `city` are free text up to 100 characters; the form offers
  GeoNames places.
- `use_gps: true` copies the visit's own consented GPS fix into the label's coordinates;
  `false` clears them; left out or `null`, they are kept. Coordinates are never typed. Asking
  for a fix the visit does not have is `422 NO_GPS_FIX`.
- `connection_kind` is `wifi`, `mobile_data` or `ethernet`; `network` is `airtel`, `jio`,
  `vi`, `bsnl`, `act` or `other`; `notes` at most 500 characters.
- Errors: unknown visit `404`; a second label for one visit `409 GROUND_TRUTH_EXISTS`.

**A listed label:** `{id, visit_id, occurred_at, link: {id, slug, label}, consent_state,
cant_tell, truth: {country_code, admin1, admin2, city}, has_coordinates, connection_kind,
vpn_used, network, notes, labeled_by: {id, name} | null, labeled_at, updated_at, recorded:
{inference_version, strict: {…}, advisory: {…}}}`. `recorded` is what the visit holds, from
the version it was inferred under, not a replay.

**The queue:** `{items[], labelled, remaining}`. `items` are visits with no label, inferred,
not rate-limited and not classified `bot`, each `{id, occurred_at, link, consent_state,
conflict_score, agreement_score, strict, advisory, asn_org, connection_class, has_gps}`.
`order=conflict` ranks by `conflict_score` descending, then newest: the visits where sources
disagreed most teach tuning more per label than easy ones, and with 30 to 60 labels which
ones you spend effort on matters. `order=recent` is newest first, for labelling the test
visit you have just made. `labelled` and `remaining` drive "12 of 40 labelled".

**The report** (`/metrics`, and `metrics` in a run):

```json
{
  "settings_version": 3, "inference_version": "m3.4+s3", "classifier_version": "m4.2+s3",
  "label_count": 41, "cant_tell": 2, "pending": 0,
  "populations": [
    { "population": "network_only", "label_count": 41,
      "levels": [
        { "level": "admin1", "label_count": 39,
          "strict_precision":  { "k": 31, "n": 31, "value": 1.0,   "ci95": [0.890, 1.0] },
          "strict_coverage":   { "k": 31, "n": 39, "value": 0.795, "ci95": [0.645, 0.892] },
          "advisory_accuracy": { "k": 36, "n": 39, "value": 0.923, "ci95": [0.797, 0.973] } } ] } ],
  "paths": [ { "path": "direct", "label_count": 41, "city_strict_precision": {…}, "city_strict_coverage": {…} } ],
  "sources": [ { "source": "geolite2", "levels": [ { "level": "city", "claims": 30, "accepted": 4, "correct": {…} } ] } ],
  "matrix": [ { "network": "jio", "connection_kind": "mobile_data", "vpn_used": false, "count": 6 } ],
  "targets": [ { "id": "admin1.strict_precision", "population": "network_only", "level": "admin1",
                 "metric": "strict_precision", "target": 0.99, "direction": "at_least",
                 "value": 1.0, "n": 31, "gated": true, "status": "met" } ],
  "passed": true
}
```

- **Populations.** `all` is every label as recorded (consented visits with their GPS).
  `consented` and `non_consented` split it by `consent_state = 'granted'`. `network_only` is
  every label **not marked VPN on**, with any GPS candidate removed before the replay: what the
  network alone says, and the population F4.AC13's network targets are gated on. `vpn` is the
  labels marked VPN on, network path: the address is the VPN's, so confirming nothing is the
  right answer, and VPN labels count in neither `network_only`, `paths` nor `sources`
  (SPEC §11 row 32).
- **Per level.** `strict_precision` is right answers over strict emissions; `strict_coverage`
  is strict emissions over labels whose truth reaches that level; `advisory_accuracy` is right
  best guesses over the same labels. A level is right only when every shallower level is too.
  Every proportion is `{k, n, value, ci95}`, with a 95 % Wilson interval; `value` and `ci95`
  are `null` when `n` is 0.
- **`paths`** split city strict precision and coverage, on `network_only`, between
  `cloudflare` (a verified `cf_colo`) and `direct` (F4.AC13).
- **`sources`** (F4.AC17): for each source and level, `claims` (labels where it proposed a
  value at that level), `accepted` (of those, accepted in the replay) and `correct` (right
  claims over `claims`). This is the evidence for down-weighting a source.
- **`targets`** are F4.AC13 as amended by SPEC §11 row 32. `direction` is `at_least` (a
  floor) or `at_most` (a ceiling: the `vpn` checks allow no strict country or state at all).
  `gated: false` is reported only (city best guess and coverage, consented city). `status`:
  `met`, `missed`, `unmeasured` (`n` is 0) or `reported`.
  `passed` is `null` when no gated target was measurable, `false` when any was missed.
- `pending` counts labelled visits not inferred yet; they are not scored.
- An unknown `settings_version` is `404`.

**A run:** `{id, run_at, origin, settings_version, inference_version, classifier_version,
git_sha, label_count, passed, note, recorded_by: {id, name} | null}`, plus `metrics` from
`/runs/{id}`. Runs are append-only. Recording one is not a configuration change, so it is
owner-only but not audited.

**`/analytics/accuracy`** (section 8.1) reads the same replay, under the active version, over
the labelled visits the filters select. It reports the `network_only` population, so its
`label_count`, `precision`, `coverage`, `advisory_accuracy` and the three `*_ci95` are the
network path's. `reason` is `no_ground_truth_labels` when no label in scope reaches that
level, and `no_strict_emissions` on a `null` precision where strict never answered.

**The CLI** (`tracelet accuracy …`, in the api container; ADR-0024):

| Command | Does |
|---|---|
| `label VISIT_ID (--country CC [--admin1 …] [--admin2 …] [--city …] [--use-gps] \| --cant-tell) [--connection …] [--vpn \| --no-vpn] [--network …] [--notes …]` | As `POST` (or as `PATCH`, when the visit is already labelled), audited with no actor |
| `unlabel VISIT_ID` | As `DELETE` |
| `labels` · `queue [--order conflict\|recent] [--limit N]` | As the `GET`s, as text |
| `report [--settings-version N \| --config-file F] [--json]` | Score a retained version, or a proposed one **without saving it** |
| `run [--note …] [--git-sha …]` | Score the active version and record a run (`origin: cli`) |
| `export --out F` | The anonymised fixture, gzipped (ADR-0024 lists what it keeps) |
| `check --fixture F [--config-file F]` | **No database.** Replay the fixture and exit `1` if a gated target is missed. What CI runs (F14.AC12) |

---

## 12. Error contract

RFC 9457 Problem Details, from a typed exception hierarchy through a single handler
(F15.AC1, ES4, ADR-0013).

```json
{
  "type": "https://tracelet/errors/validation-failed",
  "title": "Validation failed",
  "status": 422,
  "detail": "One or more fields are invalid.",
  "instance": "/api/v1/links",
  "code": "VALIDATION_FAILED",
  "trace_id": "01JBQ8X2K9YV3M7N4P6R8T0W2Z",
  "errors": [
    { "field": "destination_url", "code": "SCHEME_NOT_HTTPS", "message": "Destination must use https." },
    { "field": "interstitial_ms", "code": "OUT_OF_RANGE", "message": "Must be between 300 and 1500." }
  ]
}
```

A field error may carry `location: {lat, lng}`, a point on a map the error refers to --
today only where a geofence ring crosses itself (§9). It is **omitted**, not `null`, when
there is none, so every other error keeps its shape. *Added in M6.*

**A 5xx returns only `type`, `title`, `status`, `code` and `trace_id`.** No stack trace,
no SQL, no internal hostname (F15.AC3). The detail is written to the log under the same
`trace_id`, which is how a user report becomes diagnosable from one identifier
(F15.AC2).

### 12.1 Catalogue

| Code | Status | Meaning |
|---|---|---|
| `VALIDATION_FAILED` | 422 | Schema or field violation; `errors[]` populated |
| `UNAUTHENTICATED` | 401 | No valid session |
| `MFA_REQUIRED` | 401 | Password accepted, TOTP outstanding |
| `MFA_INVALID` | 401 | Wrong or replayed code |
| `TOTP_NOT_ENROLLED` | 403 | Enrolment incomplete; no dashboard access (F8.AC4) |
| `FORBIDDEN_ROLE` | 403 | Valid session, insufficient role |
| `CSRF_INVALID` | 403 | Missing or mismatched token, or bad `Origin` |
| `STEP_UP_FAILED` | 403 | A sensitive change asked again for the password and an authenticator code, and they were not right; names neither (ERRORS E100). **M9.2** |
| `ACCOUNT_LOCKED` | 423 | Too many failures; `Retry-After` set |
| `NOT_FOUND` | 404 | Resource absent or not visible to this caller |
| `LAST_OWNER` | 409 | Would leave zero active owners (F8.AC13) |
| `ADMIN_NOT_PENDING` | 409 | A setup link is only for an admin who has not finished setting up (ERRORS E98). **M9.2** |
| `LINK_HAS_VISITS` | 409 | Delete refused; archive instead (F1.AC10) |
| `DEFAULT_LINK_REQUIRED` | 409 | Would leave no default link |
| `NONCE_INVALID` | 410 | Enrichment nonce expired, consumed, or mismatched |
| `IP_PURGED` | 410 | Encrypted IP past its TTL. **Expected, not a fault** |
| `GEOFENCE_INVALID_GEOMETRY` | 422 | Failed `ST_IsValid`; carries the reason and the location |
| `GEOFENCE_TOO_MANY_VERTICES` | 422 | Above 2000 |
| `GEOFENCE_UNKNOWN_REGION` | 422 | A region key `/geofences/regions` does not list (ADR-0020) |
| `OUTBOX_NOT_DEAD` | 409 | Only a dead-lettered delivery is retried by hand (F7.AC6) |
| `TELEGRAM_DELIVERY_FAILED` | 502 | The test message did not arrive; `detail` is Telegram's reason, without the token (F7.AC8) |
| `RETENTION_PREVIEW_STALE` | 409 | A purge was sent with a preview over 15 minutes old, or the periods changed since it (F10.AC12). Preview again. **M7** |
| `LIFECYCLE_JOB_RUNNING` | 409 | A purge, backup or restore check of that kind is already running. **M7** |
| `BACKUP_UNAVAILABLE` | 409 | That backup has no file: it failed, is still running, or was rotated away. **M7** |
| `NOT_AUTHOR` | 403 | Only the author may change this note, and only its author or an owner delete it. **M7.7** |
| `SAVED_VIEW_EXISTS` | 409 | You already have a saved view with this name. **M7.7** |
| `SAVED_VIEW_LIMIT` | 409 | You have 50 saved views; delete one first. **M7.7** |
| `GROUND_TRUTH_EXISTS` | 409 | This visit already has a label; change that one instead. **M8** |
| `PAYLOAD_TOO_LARGE` | 413 | Body above cap |
| `RATE_LIMITED` | 429 | `Retry-After` set (F11.AC10) |
| `GEO_DB_UNAVAILABLE` | 503 | A source is missing or corrupt; inference degraded, not failed |
| `EXTERNAL_SOURCE_UNAVAILABLE` | 503 | Circuit breaker open. Informational |
| `DEPENDENCY_UNAVAILABLE` | 503 | Database or another hard dependency down |
| `MAINTENANCE_UNAVAILABLE` | 503 | The maintenance role is not configured or not set up (ADR-0022); `detail` names the missing step. **M7** |
| `INTERNAL_ERROR` | 500 | Unexpected. `trace_id` only |

### 12.2 Errors on the capture path

**The capture path never returns a JSON error to a visitor.** A visitor sees a page that
redirects, or a 404. Any internal failure is logged and the redirect still happens
(F15.AC7, NFR3.AC2). The JSON contract above governs `/api/v1` only.

---

## 13. Rate limits

| Route class | Limit | Key |
|---|---|---|
| `GET /r/{slug}`, `/r`, `/r/` | 30/min, 300/hr, burst 10 | IP prefix |
| `POST /api/v1/s/{nonce}` | Once per nonce, ever (F11.AC4); and 60/min (burst 20) | nonce; IP prefix |
| `GET /api/v1/hp/{token}` | 10/min | IP prefix |
| `POST /api/v1/auth/login` | 5 per 15 min (burst 5); 20/hr (burst 10) | identifier; IP prefix |
| `POST /api/v1/auth/mfa` | 10 per 15 min (burst 5) | IP prefix |
| `POST /api/v1/auth/reset/request` | 3/hr (burst 3) | identifier |
| `POST /api/v1/auth/recovery-code` | 10/hr (burst 5); 5/hr (burst 3) | IP prefix; identifier |
| `GET /api/v1/visits/{id}/ip` | 10/hr | admin |
| All other `/api/v1` | 120/min (burst 60) | session (built in M9.2, ERRORS E107) |
| **Outbound** Nominatim | 1/s, cached | global |
| **Outbound** external geo APIs | per-source budget + breaker | global |
| **Outbound** Telegram | per-bot budget + backoff | global |

`/auth/mfa` is keyed on the network prefix because the caller presents an opaque challenge
token at that step, not an address. The account behind the challenge is protected by the
lockout instead: since ERRORS E97 every wrong code counts toward it. (The earlier reasoning,
that the challenge is single-use, held only for a correct code.)

Both directions are covered, which is the brief requirement for upstream and downstream
limiting (F11.AC7). State lives in PostgreSQL so both Uvicorn workers share one
allowance (F11.AC8). All limits are editable without redeployment, and every change is
audit-logged (F11.AC9).

---

## 14. Client generation

The TypeScript client and its zod schemas are generated from the FastAPI OpenAPI
document by `openapi-typescript`. **CI regenerates and fails if the committed output
differs** (F14.AC9). Consequences to respect:

- Never hand-edit `web/src/api/generated/*`.
- A response-model change is an API change: update this document in the same commit.
- Generated types prove the **contract**; the zod schemas validate the **payload** at
  runtime. Both exist on purpose — a schema drift should surface as a caught validation
  error, not a `TypeError` deep in a chart component.

**As shipped in M5:** `openapi-typescript` generates types only. The zod schemas
(`web/src/api/schemas.ts`) are written by hand and each is annotated with its generated
type, so a response-model change that the schema does not follow fails `tsc`. Checked in
M5: adding a field to `StageMix` makes `./scripts/tl openapi-check` fail until the client
is regenerated and committed.
