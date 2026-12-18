# ADR-0042 — Clean links: `go.soliton.in/{slug}`

**Status:** Accepted (2026-12-18). Asked for by the repository owner.
**Deciders:** repository owner
**Amends:** SPEC F1.AC1, F1.AC12, F2.AC1 (SPEC §11 row 52); ADR-0033 (what the link host serves)
**Relates to:** ADR-0029 (fallback pages), ADR-0034, CLAUDE.md invariants 1, 3, 7

---

## Context

`/r/` keeps slugs apart from the dashboard's own addresses. Since ADR-0033 links have a host
of their own, which serves no dashboard, so there the prefix separates nothing and only
makes a shared address longer.

Links already posted or printed as `/r/{slug}` must keep working.

## Decision

1. **On the link host, `GET /{slug}` is `GET /r/{slug}`.** Caddy rewrites it internally: no
   redirect, so no extra round trip and no 3xx (F2.AC1). The query string is kept. The
   application still has one capture path, and its host gate is unchanged.
2. **`/r/{slug}`, `/r` and `/r/` keep working on every host,** for good.
3. **The main site and the dashboard host are unchanged.** There a bare slug would shadow
   the application's pages.
4. **The dashboard shows and copies the short form** when a link host is set
   (`capture_url`, and `link_base_url` in `/auth/me`, now "what a slug is appended to").
5. **`privacy` and `cdn-cgi` are reserved** and refused as slugs: the link host already
   serves the notice at `/privacy`, and Cloudflare owns `/cdn-cgi`.
6. **The fallback pages cover the short form.** Caddy restores the visitor's original
   address before running error routes, so the rewrite does not reach them; the snippet
   takes the prefix as an argument.

## Consequences

- A request for any 4-32 character name on the link host (`/login`, `/admin`) now reaches
  the api and gets the unknown-link 404 instead of Caddy's. It passes the same per-network
  limit as `/r/{slug}`. Names with a dot or a further slash still stop at Caddy.
- The bare host, `go.soliton.in/`, stays a 404; `/r` remains the default link's address.
- A new page on the link host needs its name added to the reserved list first. A unit test
  holds the Caddyfile and the application to the same list.

## Considered instead

| Option | Why not |
|---|---|
| Redirect `/{slug}` to `/r/{slug}` | An extra round trip, a 3xx, and the long form in the address bar |
| A second route in the application | Two capture paths to keep alike, and it would exist on the dashboard host too |
| Cloudflare URL rewrite rule | Configuration outside the repository, untested by CI |
| Retire `/r/` | Breaks every link already shared |
