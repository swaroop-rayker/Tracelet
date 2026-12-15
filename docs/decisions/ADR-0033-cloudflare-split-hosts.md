# ADR-0033 — Two hosts behind Cloudflare: a capture-only link host and a dashboard host

**Status:** Accepted (2026-12-15). Requested by the repository owner ("configure the reverse
proxy and the app to serve `go.soliton.in` and `tracelet.soliton.in` and fix Cloudflare
Error 525").
**Amended by:** ADR-0038 (2026-12-15): the DuckDNS site no longer runs beside the split
hosts, and the origin admits Cloudflare's ranges only.
**Deciders:** repository owner
**Amends:** ADR-0012 (deployment topology: one site address); SPEC F13.AC5, F13.AC6
(SPEC §11 row 41); MILESTONES M9.1
**Relates to:** ADR-0025 (development tunnel trust), ADR-0026 (images from Docker Hub),
ADR-0029 (Caddy's fallback pages), F2.AC11, F13.AC2, CLAUDE.md invariants 1, 3, 4, 7

---

## Context

M9 deployed on the free subdomain `tracelet.duckdns.org`, Caddy alone on ports 80 and 443
(inspected on the VM on 2026-12-15: `docker-proxy` for `tracelet-caddy-1` holds 80/tcp,
443/tcp and 443/udp; there is **no Nginx** and no second proxy to chain). The owner bought
`soliton.in`, put it on Cloudflare with the proxy on, and pointed two names at the VM:

- `go.soliton.in` -- where links shared on Instagram and elsewhere will live;
- `tracelet.soliton.in` -- the dashboard.

Both answer **Error 525** (SSL handshake failed): Cloudflare connects to the origin with
SNI `go.soliton.in`, and Caddy has no site, so no certificate, for that name.

Three more facts shape the answer:

1. **A capture host should not serve the dashboard.** A link opened inside Instagram's
   in-app browser is one tap from `/login` on the same host. Nothing there is unprotected
   (session + TOTP), but the dashboard's existence, its scripts and its API are needless
   surface on the host that every visitor and every crawler sees.
2. **The DuckDNS name must keep working** while links shared on it age out (SPEC §11 row
   33 anticipated exactly this).
3. **Cloudflare's own "Full (strict)" mode needs a certificate it trusts on the origin.**
   Let's Encrypt through the proxy works but couples issuance to Cloudflare's settings
   (HTTP-01 through the proxy, or a DNS API token on the VM). Cloudflare's **Origin CA**
   issues a 15-year certificate for `soliton.in` and `*.soliton.in` that Cloudflare -- and
   only Cloudflare -- trusts, with nothing to renew on the box.

## Decision

1. **Caddy serves three kinds of host from one image**, chosen by environment:
   - `TRACELET_SITE_ADDRESS` (unchanged): the full application -- dashboard, API, capture --
     with its own Let's Encrypt certificate. `tracelet.duckdns.org` in production today.
   - `TRACELET_DASHBOARD_HOST` (new, e.g. `tracelet.soliton.in`): the full application too.
   - `TRACELET_LINK_HOST` (new, e.g. `go.soliton.in`): **capture only** -- `/r`, `/r/`,
     `/r/*` (the capture page, its `POST /r` and markers, ADR-0034) and `/privacy`.
     Everything else is a plain `404` that names nothing: no SPA, no `/api/*`, no `/login`,
     no redirect to the dashboard (a redirect would announce where it lives).
   The two Cloudflare hosts are enabled by `TRACELET_EDGE_PROFILE=cloudflare`, which makes
   the Caddyfile import `edge/cloudflare.caddy`; the default profile, `direct`, imports an
   empty file, so a deployment without them -- CI, development, the free subdomain alone --
   needs no certificate files.
2. **The Cloudflare hosts present the Origin CA certificate** from
   `secrets/cf-origin/origin.pem` and `origin.key` (key mode `0600`), mounted read-only into
   Caddy. Cloudflare's SSL mode is **Full (strict)**. The files are never in the image,
   the repository or a backup.
3. **The Cloudflare hosts accept connections only from Cloudflare** (and from private
   addresses, so `curl --resolve ... 127.0.0.1` on the VM still works). Anyone who finds the
   origin's address and asks it for `go.soliton.in` directly gets a `404`. The DuckDNS host
   stays open to everyone, as it must.
4. **The real visitor address**, three layers, each independent of the others:
   - Caddy trusts Cloudflare's published ranges (`trusted_proxies`, the same list as
     `net.CLOUDFLARE_RANGES`, kept equal by a unit test) and reads `CF-Connecting-IP`, so its
     own notion of the client -- `client_ip`, used by its access log -- is the visitor.
     The access log keeps `client_ip` masked to /24 and /48 (unchanged) and **no longer
     writes `remote_ip`**, which on these hosts is a Cloudflare edge or the Docker gateway.
   - The application keeps F13.AC6 unchanged: `X-Tracelet-Peer-IP` (Caddy's
     `{remote_host}`, unforgeable) must be inside a Cloudflare range before
     `CF-Connecting-IP`, `CF-Ray`, `CF-IPCountry` or any other `cf-*` header is believed.
     `TRACELET_BEHIND_CLOUDFLARE=true` in production; a DuckDNS visitor, whose peer is
     themselves, is still attributed to their own address.
   - Every Cloudflare request header -- `CF-Connecting-IP`, `CF-Ray`, `CF-IPCountry`,
     `cf-ipcity`, `cf-region`, `cf-region-code`, `cf-timezone`, `cf-iplatitude`,
     `cf-iplongitude` -- passes through Caddy to the application untouched (Caddy's
     `reverse_proxy` forwards request headers by default; nothing strips them). What the
     application keeps of them is ADR-0034's business.
5. **The application knows the hosts too.** `TRACELET_LINK_HOST` builds every share URL and
   QR code (`capture_url`); `TRACELET_DASHBOARD_HOST` builds every link a message carries
   (enrolment, reset, alerts, digests); CSRF accepts the dashboard host and the site address
   as origins. A request that reaches the application on the link host for anything but the
   public capture surface is answered `404` by the application as well (defence in depth,
   should Caddy's routing ever be wrong).
6. **Deploys validate before they restart.** `tl deploy` runs `caddy validate` on the new
   image with the production environment before replacing the running Caddy, and refuses
   when the Cloudflare profile is on but a host, the certificate or the key is missing or the
   key is not `0600`.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Nginx in front of Caddy, or replacing Caddy | No Nginx exists on the VM; a second proxy is a second place for `CF-Connecting-IP` to be lost or forged, and ~10 MB more on a 1 GB box. Caddy already terminates TLS and carries the CSP, fallback pages and limits (ADR-0029, ADR-0010) |
| Let's Encrypt through the Cloudflare proxy | Works with HTTP-01 only while "Always Use HTTPS" and the proxy cooperate, or with a DNS API token on the VM -- a credential that can rewrite the zone. The Origin CA needs neither and lasts 15 years |
| One host for everything on `soliton.in` | Puts the dashboard one tap away from every Instagram visitor; the owner asked for the split |
| Redirect dashboard paths on the link host to the dashboard host | Tells anyone who probes `/login` where the dashboard lives |
| Firewall the VM to Cloudflare's ranges | The DuckDNS name must stay reachable directly until old links age out |
| Authenticated Origin Pulls (mTLS) now | Stronger than an address check, but if it is enabled on the origin before the Cloudflare zone, every request fails with 525 again. Recorded as the next step (RISKS R31) |
| Fetching Cloudflare's ranges at boot | A network dependency on the start-up path; the pinned list fails safe (ADR-0025's reasoning, `net.py`) |

## Consequences

**Positive:** 525 is gone; the capture host exposes nothing but capture; the dashboard sits
behind Cloudflare's TLS and DDoS absorption; the free subdomain keeps working; S8's colo and
`CF-IPCountry` become available on the Cloudflare path (M9.1's deferred checks).

**Negative, accepted:**
- A new secret pair to keep out of git and in the password manager (`secrets/cf-origin/`).
- The Cloudflare ranges are now pinned in two places (Caddyfile and `net.py`); a unit test
  fails if they differ.
- Replacing the Caddy container still drops connections for a second or two during a deploy
  (as every deploy since M9 has); the API's own restarts stay covered by ADR-0029.
- **The VM's address is ephemeral** (RUNBOOK §8). DuckDNS re-points itself every five
  minutes; Cloudflare's DNS records do not. A stop and start of the VM breaks both
  `soliton.in` names until the records are edited (RISKS R32, accepted: reboot rather than
  stop, and edit the records by hand after a stop; earlier options were to reserve a static address or
  add a Cloudflare DNS updater).
