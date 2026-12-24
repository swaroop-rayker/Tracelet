# AGENTS.md - Tracelet

Operating rules for any AI agent or person working in this repository. Read this first.

- **Keep this file under 24,000 bytes.** Antigravity cuts off a longer rule file.
- **This repository is public.** Never write server names, addresses, personal details or
  secret values into it.
- `HANDOFF.md`, if present, says what is in progress.
- `CLAUDE.md` is the older version of these rules and still exists. If it disagrees with this
  file, stop and ask the owner. Code and docs cite it by number ("CLAUDE.md invariant 1", "CLAUDE.md
  section 5"); the table at the end says where each part lives here.

---

## 1. Project Overview & Architecture

Tracelet is a self-hosted visitor-intelligence platform with two surfaces:

1. **Public capture:** a tracking link records permitted telemetry, then sends the visitor to a
   destination an admin configured.
2. **Admin dashboard:** protected; analytics, geofences, system health. Roles: `owner`, `analyst`.

Audience: India first, works globally. Production: **one GCP e2-micro (1 vCPU, 1 GB RAM, 2 GB
swap, 30 GB disk). Free tier only.**

### Stack

| Part | Choice |
|---|---|
| API | Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 async (asyncpg), Alembic (psycopg) |
| Database | PostgreSQL 16 + PostGIS. Also the queue, rate limiter and shared state |
| Web | React 19, strict TypeScript, Vite, Tailwind 4, TanStack Query, zod, ECharts, Leaflet + Geoman |
| Edge | Caddy (TLS, CSP, static SPA, fallback pages); Cloudflare in front in production |

Three containers: `caddy`, `api`, `db`. `cli` is a one-off using the api image. There is
deliberately **no** Redis, Celery, Prometheus, Node runtime or map tile service (ARCHITECTURE 1.1).

### Key directories and entry points

| Path | What it is |
|---|---|
| `scripts/tl` | **The** task runner; the `Makefile` only delegates to it |
| `api/src/tracelet/main.py` | App factory `create_app()`, middleware, lifespan |
| `api/src/tracelet/config.py` | All settings, validated at boot |
| `api/src/tracelet/cli/main.py` | `tracelet` CLI: admin, geodb, inference, analytics, accuracy, backup |
| `api/src/tracelet/capture/` | Capture path, enrichment, overload, fallback pages, links and visits APIs |
| `api/src/tracelet/inference/`, `classify/`, `geofence/` | Location, human or bot, geofence matching |
| `api/src/tracelet/worker/scheduler.py` | Periodic jobs, single instance by advisory lock |
| `api/src/tracelet/notify/` | Transactional outbox, Telegram, email |
| `api/alembic/` | Forward-only migrations |
| `api/openapi.json`, `web/src/api/generated/` | **Generated.** Never edit by hand |
| `web/src/main.tsx`, `App.tsx`, `router.ts` | Dashboard entry and routes |
| `web/src/components/ui/`, `components/map/`, `styles/` | Primitives, maps, tokens |
| `web/scripts/` | Builds the map boundary data |
| `Caddyfile`, `caddy/edge/{direct,cloudflare}.caddy` | Edge config; profile chosen by `TRACELET_EDGE_PROFILE` |
| `db/init/` | First-boot extensions, roles and grants |
| `docs/` | Source of truth (see section 4) |

### Data flow

```
GET /r/{slug} -> Caddy -> api: resolve link, rate limit, read server-side signals
  -> COMMIT the visit                      (it now exists; everything after is optional)
  -> 200 HTML page, never a 3xx            (inline JS sends POST /r, then redirects)
  -> enrichment arrives, or the sweeper finalises the visit without it after 90 s
  -> classify -> infer location -> evaluate geofences -> outbox row, same transaction
  -> outbox worker -> Telegram
```

- **Fallback:** if the api cannot answer, Caddy serves a stored redirect page per link (ADR-0029).
- **Overload:** a rate-limited or shed visitor is redirected at once, without a full capture.
- **Location:** 11 sources vote. *Strict* fields abstain when unsure and drive geofences and
  alerts; *advisory* fields are the best guess and are what the dashboard shows (ADR-0005, 0018).
- **Hosts (ADR-0033, 0038, 0042):** the link host serves capture and `/privacy` only, and takes
  `/{slug}` as well as `/r/{slug}`; the dashboard host serves the app. Production is reachable
  only through Cloudflare.
- **Analytics** read rollups, falling back to raw rows; the response says which (ADR-0016).

---

## 2. Commands & Environment

Everything runs in containers; no Python or Node is needed on the host. On Windows, run these
from Git Bash (`make` is not installed there; `make <task>` is the same thing where it is).

```bash
# First run
cp .env.example .env
TRACELET_BOOTSTRAP_EMAIL=you@example.com ./scripts/tl bootstrap   # prints a one-time enrolment URL

# Every day
./scripts/tl up            # start          (down = stop, ps = status)
./scripts/tl logs api      # follow logs
./scripts/tl psql          # database shell
./scripts/tl fmt           # ruff format, ruff --fix, prettier --write
./scripts/tl verify        # the full gate: 14 checks, about 15 minutes. Run before every PR
./scripts/tl help          # every task

# Schema and API changes
./scripts/tl revision "add visits table"
./scripts/tl migrate
./scripts/tl openapi       # regenerate openapi.json and the TypeScript client
```

Single checks, for a fast loop:

```bash
T="docker compose --profile tools run --rm"
$T --no-deps api-tools ruff check src tests spikes
$T --no-deps api-tools ruff format --check src tests spikes
$T --no-deps api-tools mypy src tests spikes
$T --no-deps api-tools pytest tests/unit -q
docker compose stop api && $T api-tools pytest tests/integration/test_links_api.py -q
$T --no-deps web-tools npx tsc --noEmit
$T --no-deps web-tools npx eslint src
$T --no-deps web-tools npx prettier --check "src/**/*.{ts,tsx,css}"
$T --no-deps web-tools npx vitest run src/components/map/map.test.ts
```

Seeing a UI change on the real edge (the image contains the built SPA, so rebuild it):

```bash
docker compose build caddy && docker compose up -d caddy api    # then https://localhost
```

**Release and deploy** (`docs/RUNBOOK.md` section 3). Only when the owner asks:

```bash
./scripts/tl release --push     # workstation, clean commit: build, check, push images
# on the server:  git fetch && git checkout <full commit> && ./scripts/tl deploy
./scripts/tl live-check https://<site>
```

### Environment variables (names only)

`.env.example` documents every one; `.env` and `secrets/` are git-ignored. Development accepts
the example defaults; **production refuses to start** on them.

- **Required in production:** `TRACELET_ENV`, `TRACELET_SITE_ADDRESS`, `POSTGRES_DB`,
  `POSTGRES_USER`, `POSTGRES_PASSWORD`, `TRACELET_DB_APP_PASSWORD`, `TRACELET_DB_MAINT_PASSWORD`,
  `TRACELET_DB_MIGRATE_PASSWORD`, `TRACELET_DATABASE_URL`, `TRACELET_MIGRATE_DATABASE_URL`,
  `TRACELET_SESSION_SECRET`, `TRACELET_PEPPER_STABLE`, `TRACELET_PEPPER_ROTATING`,
  `TRACELET_PEPPER_FP`
- **Behind Cloudflare:** `TRACELET_EDGE_PROFILE`, `TRACELET_BEHIND_CLOUDFLARE`,
  `TRACELET_LINK_HOST`, `TRACELET_DASHBOARD_HOST` (must equal the site address)
- **Integrations:** `TRACELET_TELEGRAM_BOT_TOKEN`, `TRACELET_TELEGRAM_OWNER_CHAT_ID`,
  `TRACELET_EMAIL_PROVIDER`, `TRACELET_BREVO_API_KEY`, `TRACELET_EMAIL_FROM`,
  `MAXMIND_ACCOUNT_ID`, `MAXMIND_LICENSE_KEY`, `IP2LOCATION_TOKEN`, `IPINFO_TOKEN`
- **Optional hardening:** `TRACELET_PASSWORD_PEPPER`, `TRACELET_PASSWORD_PEPPER_PREVIOUS`
- **Secret files:** `secrets/ip_key` (AES-256; backups exclude it on purpose),
  `secrets/cf-origin/origin.pem` and `origin.key`

---

## 3. Codebase Quirks & Gotchas

`docs/ERRORS.md` records every bug with its cause and prevention. **Search it before debugging.**
The ones most likely to catch you again:

### Requests, transactions, state

- **Middleware owns the request transaction** and commits before the response leaves. Do not add a
  `yield session` dependency: it commits after the response and reports failures as 200 (E11).
- **A 4xx commits too,** so audit rows survive. Validate *before* mutating, or roll back (E14).
  Use `audit.record(..., independent=True)` for events that must survive a rollback.
- **State that outlives a request lives in PostgreSQL,** never in process memory, even though
  production runs one worker today (E10). Workers are recycled.
- **An empty environment variable is not an unset one.** Settings treat blank as unset (E5).
- `INET` columns come back as `ipaddress` objects, not strings (E13).
- Nullable `JSONB` columns need `JSONB(none_as_null=True)`, or SQL `IS NULL` misses them (E74).
- Argon2 runs through `crypto.hashing.off_loop`; calling it on the event loop stalls redirects (E96).
- A streamed response needs its own session; the request's is already closed.

### Tests

- **Integration tests share the development database.** Stop the running `api` first: its
  scheduler processes the tests' visits (E36). `tl verify` pauses it for you.
- Tests restore what they change, through the same code path that changed it (E56, E69).
- Integration runs delete every `%@example.test` admin, including one you made for manual QA.
- **Do not create real-looking visits by hand.** A real browser's visit is classed `human` and can
  alert the owner. Use a link whose alerts are all `silent`, and delete it afterwards.
- State-changing API calls need both `Origin: https://localhost` and `X-CSRF-Token`. Test clients
  must use https, because the session cookie is `Secure`.
- Sessions are bound to the user agent, so switching to mobile emulation signs you out. Sign-in is
  rate limited: save and reuse a browser session.

### Edge, CSP and capture

- **The CSP is strict.** Import `z` from `@/api/zod`, never `zod`: it disables an eval probe that
  the CSP reports on every page (E44, E54).
- A CSP listener attached after load misses load-time violations. Attach it before navigation and
  test against Caddy, not Vite, in Chromium, Firefox and WebKit.
- Every server-rendered page declares `<link rel="icon" href="data:,">` (E63).
- **Caddy gives error routes the visitor's original address,** not a rewritten one, so the fallback
  snippet takes the allowed prefix as an argument (ADR-0042).
- **Lists kept in step, with tests:** Cloudflare ranges (`Caddyfile`, `cloudflare.caddy`,
  `net.py`) and reserved slugs (`@clean` in the `Caddyfile`, `RESERVED_SLUGS` in `links_router.py`).
- Believe `CF-Connecting-IP` only when the peer is a verified Cloudflare address.

### Maps (`web/src/components/map/`)

- Self-hosted boundaries only; **no tiles and no third-party requests** (ADR-0017, 0041).
- **Region codes, names and IDs are frozen** in `web/scripts/boundary-ids.json`: saved geofences
  depend on them. Known oddities (Taiwan `CN-TW`, Kosovo within Serbia, two `AU` features, Malta's
  retired council codes) are kept on the owner's decision.
- **Borders follow Natural Earth's India point of view.** Stop and ask if a source would change that.
- `web/public/geo/<version>/` is generated and only `.br` files are committed. The version hashes
  `build-boundaries.mjs` itself, so even reformatting that script breaks the match.
- A full rebuild takes about 35 minutes and 7 GB of RAM; `--reuse-close=<version>` takes about 3.
  Inputs are in the git-ignored `.geo-sources/`. **Keep that folder:** the exact OpenStreetMap file
  cannot be downloaded again.
- Every kind of layer gets its own pane with an explicit z-index (E57). Display-only canvases need
  `pointer-events: none`, or they swallow clicks.
- Every effect cleanup first checks that its map is still the current one (E55).
- The world repeats: use `worlds.ts` for anything drawn or picked past 180 degrees (E113).

### Windows, Docker and CI

- **Git Bash rewrites Unix-looking paths.** Prefix `docker run -v` with `MSYS_NO_PATHCONV=1`, and
  pass container paths as relative ones (E6).
- **Git stores LF.** Python on Windows writes CRLF unless you pass `newline=""`. Check with
  `git ls-files --eol <file>`.
- `web/node_modules` may hold Linux binaries installed by the tools container, so Vite can fail
  on the host. Run web tools in `web-tools`.
- Lint `src`, not `.`: the generated map files make a full-tree Prettier run take minutes.
- Antivirus that re-signs HTTPS breaks downloads inside containers. Put its root certificate in
  `api/certs/*.crt`, which is git-ignored (E21).
- Use `docker compose run --rm cli ...` for one-off commands, never `run api`: the api service holds
  a fixed address (E80).
- **CI runs only for pull requests into `main`.** For a stacked PR:
  `gh workflow run ci.yml --ref <branch>`.
- CI repeats `db/init` inline; change both together (E73, E108). Python tools are pinned to ranges,
  so a rebuilt image can fail on untouched code (E99).

### Production memory

- Steady state is close to the limit. On the server, avoid `docker compose` subcommands, large log
  dumps and Python in the api container: they can trigger the "Shedding visits" banner. Prefer
  `docker logs --since ...`, one light command at a time.
- **Argon2id stays at `m=32MiB, t=3, p=1`.** Library defaults can exhaust the server in one login.
- `.mmdb` files are memory-mapped; never read one into bytes. Geo updates stream to disk and
  validate in a memory-capped subprocess.
- Every container keeps its `mem_limit`. State the expected RSS of any new dependency, container or
  long-lived cache before merging it (ARCHITECTURE section 6).
- Pool size times workers, plus 4 reserved, must fit `max_connections`; settings check it at boot.

---

## 4. Coding Conventions & Preferences

### Invariants (numbering is fixed: code and docs cite it)

1. **The redirect must never fail.** Whatever breaks, the visitor still reaches the destination.
   Degrade the telemetry, never the journey.
2. **Server-side capture is authoritative.** Client-side enrichment is extra and may always fail.
3. **No open redirect.** Destinations come only from `links.destination_url`, set by a signed-in
   admin; never from a query, header or path.
4. **Never store a raw IP in plaintext.** HMAC, `/24` or `/48` prefix and ASN are durable; the full
   address is AES-256-GCM only, with a TTL.
5. **Never act on a location we do not believe.** Only strict fields drive geofences, "confirmed"
   alerts and accuracy metrics. Advisory fields always show their confidence and evidence.
6. **Never notify on a bot.** Alerts fire only for `classification='human'`.
7. **Public paths stay boring.** Never `track`, `collect`, `analytics`, `pixel`, `beacon` or
   `telemetry` in a public path or query key; content blockers kill those requests.
8. **Nothing in `docs/private/` is ever committed,** cited or treated as authority.
9. **Only `owner` performs destructive or configuration actions,** and each writes an `audit_log` row.
10. **Every inference or classification result is stamped** with `inference_version` and
    `classifier_version`.

### Documentation is the source of truth

**If code and docs disagree, stop and ask. Never silently change a requirement: propose it and
wait.** Update docs in the same change:

| Change | Update |
|---|---|
| Requirement | `docs/SPEC.md` (F/AC-ID, and log it in section 11) |
| Schema, index, invariant | `docs/DATA_MODEL.md` and an Alembic migration in the same commit |
| Endpoint, payload, error | `docs/API.md`, then `tl openapi` |
| Component or data flow | `docs/ARCHITECTURE.md` |
| Architectural decision | **A new `docs/decisions/ADR-000N-<slug>.md`, before the code** |
| Milestone | `docs/MILESTONES.md` |
| Risk or spike result | `docs/RISKS.md` |
| Bug fixed | `docs/ERRORS.md`: symptom, root cause, fix, prevention |
| UI token, primitive, layout | `docs/DESIGN.md` |
| Deploy or operations | `docs/RUNBOOK.md` |

### Code

- **Typed everywhere, strict:** `mypy --strict` and strict `tsc`. No `Any` or `any`. A
  `# type: ignore[code]` needs an error code and an inline reason.
- Python: ruff, 100 columns, no blocking calls in async code, `pathlib`, no unexplained
  `except Exception`.
- TypeScript: strict type-checked ESLint and Prettier; `import type` for types; `@/` maps to `src/`.
- **Errors:** typed exceptions in `errors.py`, one handler, RFC 9457 JSON. Every response and log
  line carries a ULID `trace_id`; internal detail goes only to the log.
- **Time:** UTC `timestamptz`, ISO 8601 in payloads, shown in the admin's timezone (default
  `Asia/Kolkata`).
- **API payloads:** parsed with zod before a component sees them.
- **Tests:** unit tests for domain logic; integration tests against real PostgreSQL + PostGIS.
- **Migrations are forward-only.**
- Comments explain *why*, and cite the F/AC-ID, ADR or E-number.

### UI (`docs/DESIGN.md` Part III, UI-1 to UI-25, and its section 15 checklist)

- Build from `components/ui/`; tokens only: no raw colours, radii, shadows or font sizes.
- Every data surface is a `Panel` with four states: loading, error with trace id, empty with a
  reason, data. Unknown is a dash with a reason, never zero.
- View state lives in the URL. Everything works by keyboard. No dead controls.
- Destructive actions confirm and name the object. Owner-only actions are visible but disabled for
  analysts, with the reason.
- Check semi-dark, dark and light at 1440, 1024 and 390 px, with no CSP violations.

### Git and PRs

- Conventional commits with the F-ID as scope: `fix(F9): keep the map under the header`. Types:
  feat, fix, docs, refactor, test, chore, perf, build, ci, revert. Header at most 100 characters.
- Branch from `main`; one PR per milestone, or per self-contained fix. CI must be green to merge.

### Owner preferences

- **Ask before committing, opening a PR, merging, releasing or deploying,** unless the owner has
  asked for that step.
- For UI work, show before and after screenshots of the real app, and look at them yourself first.
- Report honestly: say what was not tested, and give measured numbers. Compare performance by
  running old and new builds back to back on an idle machine.
- **A correct state matters most;** city is a nice-to-have. Never trade state precision for city
  coverage.
- Stay on the free tier. Prefer fixing the cause to adding a workaround.

### Strictly banned

- Mocking the database in integration tests.
- A new dependency without a line in ARCHITECTURE section 8 (reason and alternatives); `numpy`,
  `scipy` or `pandas` unless nothing else works.
- Inline styles, injected `<style>`, CSS-in-JS kits, or a new UI dependency without an ADR or
  ledger entry.
- Importing `zod` or `lucide-react` directly; use `@/api/zod` and `@/components/icons`.
- Hand-editing generated files, or skipping hooks or checks to get a green result.
- Committing `docs/private/`, `.env`, `secrets/`, keys, dumps or geo databases.
- ML-based bot detection (ADR-0011), and collecting names, page content or cross-site history
  (SPEC F3.AC7, OOS1-OOS6).

---

## Where old `CLAUDE.md` references live here

| `CLAUDE.md` | Here |
|---|---|
| Section 1, what it is | Section 1 |
| Section 2, doc maintenance | Section 4, "Documentation is the source of truth" |
| Section 3, engineering standards | Section 4, "Code", "UI", "Git and PRs", "Strictly banned" |
| Section 4, invariants 1-10 | Section 4, "Invariants", same numbers |
| Section 5, memory discipline | Section 3, "Production memory" |
| Section 6, commands | Section 2 |
| Section 7, where to look | Section 1 directories; section 4 documentation table |
