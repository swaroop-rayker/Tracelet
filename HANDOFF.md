# HANDOFF - Tracelet

**As of 2026-12-24.** A snapshot, not a source of truth: `docs/` wins if they disagree. Read
[AGENTS.md](AGENTS.md) first for rules, commands and gotchas. Delete this file once it is used up.

## 1. Current goal

**Moving the project from Claude Code to Google Antigravity.** No feature, bugfix or refactor is
in progress. The only work in flight is documentation: `AGENTS.md` and this file.

## 2. Current state

| | |
|---|---|
| `main` | `a8641b5`, CI green |
| Production | `a8641b58b62b`, the same commit; healthy on 2026-12-24 |
| This branch | `docs/agents-and-handoff`: `AGENTS.md` and `HANDOFF.md` only, no code |
| Open PRs, stashes | None when this was written |
| Uncommitted | Only `.claude/` (local tool settings): never commit it |
| Local stack | Stopped; `./scripts/tl up` starts it |

**Finished, merged and deployed (2026-12-17 and 18):**

| PR | What | Where |
|---|---|---|
| #20 | Geography map overflow, top-aligned lists, tables that scroll in their card (E109-E111) | `web/src/styles/data.css`, `components/map/fit.ts`, `components/ui/data.tsx` |
| #21 | Map boundaries in four detail tiers (ADR-0041, E112) | `web/scripts/build-boundaries.mjs`, `components/map/{boundaries,useBoundaries,crisp,ink}.ts` |
| #22 | Clean links, `/{slug}` on the link host (ADR-0042) | `Caddyfile` `@clean`, `RESERVED_SLUGS` in `capture/links_router.py`, `Settings.link_base_url` |
| #23 | The whole world repeats past the date line (E113) | `components/map/worlds.ts`, `clipRepeats` in `crisp.ts` |

**Not verified:**
- The signed-in maps on the *live* site. #21 and #23 were checked on local production builds; the
  owner has not yet confirmed them in production.
- `AGENTS.md` has not been loaded in Antigravity.

**Half-finished:** nothing in the code. Open milestone items are in section 5.

## 3. Active decisions and trade-offs

Settled with the owner. Do not reopen them without new evidence.

**Agent files**
- `AGENTS.md` stays under 24,000 bytes, because Antigravity cuts off longer rule files. Detail
  belongs in `docs/`.
- `CLAUDE.md` stays for now: about 110 files cite it by section or invariant number. `AGENTS.md`
  keeps the invariant numbers and ends with a mapping table.

**Maps (ADR-0041)**
- Canvas, one per pane. *Ruled out:* SVG, whose first render was slower with this much detail.
- Simplification error of 0.6 px for the world tiers. *Ruled out:* 1 px, which looked blocky and
  moved Muzaffarabad out of India.
- Shared borders are drawn once and widened by `sharedWeight()` to look as they did. *Ruled out:*
  the plain width, which looked fainter.
- Repeats are made when a path is clipped (`clipRepeats`). *Ruled out:* copying features near 180
  degrees (`acrossTheSeam`, now removed): it caused E113.
- *Ruled out:* tile services, API keys, smoothing or splines, and changing region IDs.

**Clean links (ADR-0042)**
- Caddy rewrites internally. *Ruled out:* a redirect (extra round trip, and a 3xx), a second api
  route, a Cloudflare rule, and retiring `/r/`. Every `/r/` link must keep working.

## 4. Known issues and blockers

**No failing tests and no blockers.** Known limits:

- **Tor list warning.** Downloads of `tor-exits` failed briefly on 17 and 18 December
  (`ConnectError`) and recovered; the six on record since 23 December all succeeded. One failure
  shows a warning for up to six hours (`RETRY_AFTER` in `inference/geodb/maintenance.py`), although
  the installed copy keeps working.
- **Map data.** 505 catalogue divisions have no outline. GeoNames retired Malta's 48 council codes
  and renamed three divisions (`BZ.05`, `RU.66`, `TW.01`); the old IDs are kept on purpose, so new
  visits there do not match the map.
- **Zooming** drops an occasional frame (worst 67-83 ms with the CPU slowed 4x), and line widths
  scale during the zoom animation. Accepted.
- **Out-of-date docs:** `docs/ARCHITECTURE.md` section 5.5 says two Uvicorn workers (production runs
  one, ADR-0028); `docs/KICKOFF.md` section 3 says there is no email provider (Brevo, ADR-0035).
- **QA scripts are not in the repo.** The Playwright checks were throwaway scripts. Write new ones
  against `https://localhost` (Caddy, not Vite).

**Waiting on the owner:** confirming the live maps; real-device visits and more location labels (step 5).

## 5. Ordered next steps

Ask the owner before each commit, PR, merge, release or deploy, unless they asked for that step.

- [ ] **1. Merge this branch.** Open a PR from `docs/agents-and-handoff` into `main`.
      *Verify:* CI is green; only `AGENTS.md` and `HANDOFF.md` changed. No deploy is needed.
- [ ] **2. Check that Antigravity loads `AGENTS.md`.** Open the repo and ask it for invariant 5 and
      the command that runs the full gate.
      *Verify:* it answers "never act on a location we do not believe" and `./scripts/tl verify`.
- [ ] **3. Fix the two out-of-date docs.** Edit `docs/ARCHITECTURE.md` section 5.5 (one worker; keep
      the shared-state rule) and `docs/KICKOFF.md` section 3 row 1. Add `AGENTS.md` to the layout in
      ARCHITECTURE section 9.
      *Verify:* the text matches `TRACELET_WEB_CONCURRENCY` in `.env.example`, ADR-0028 and ADR-0035.
- [ ] **4. Retire `CLAUDE.md`, only when the owner says so.** Repoint every reference to `AGENTS.md`,
      keeping invariant numbers and converting section numbers with its mapping table. Then delete
      the file and the notes about it in `AGENTS.md`. Applied migrations in `api/alembic/versions/`:
      change comments only.
      *Verify:* `git grep "CLAUDE.md"` returns only history you chose to keep; `./scripts/tl verify`
      passes.
- [ ] **5. Close the open items in `docs/MILESTONES.md`** (M8, M9.1, M9.2). They need the owner's
      devices or accounts:
  - 30+ location labels across Indian carriers (8 at the last count), then per-source accuracy
  - one real visit on mobile data and one on Wi-Fi through Cloudflare, with the full derivation
  - a forged `CF-Connecting-IP` tested on the real edge (F13.AC6)
  - response times through Cloudflare (NFR2.AC2, AC3)
  - Search Console and the Safe Browsing review, with the outcome in `docs/RISKS.md` R8

      *Verify:* each item's own wording in MILESTONES; tick it in the same change.
- [ ] **6. Optional: quieter Tor warnings.** Retry a failed connection a few times in
      `api/src/tracelet/inference/geodb/installer.py` (the `httpx.AsyncClient` near line 285) before
      recording a failure. Offered to the owner, not approved.
      *Verify:* a new case in `api/tests/integration/test_geodb_installer.py`, where the first
      connection fails and the second succeeds; an ERRORS entry; `./scripts/tl verify`.
- [ ] **7. Optional: the next feature.** Suggested, not approved, in this order: a geofence rehearsal
      (replay past visits against a draft fence), honest totals (ranges on map counts), "what would
      change this answer?" per visit, and a network trust map. Write a proposal and an ADR, and wait
      for approval before any code.
