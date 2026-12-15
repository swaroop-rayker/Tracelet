# ADR-0038 — Production is reached only through Cloudflare; the DuckDNS site is retired

**Status:** Accepted (2026-12-15). Requested by the repository owner ("we can safely remove
DuckDNS, it is of no use"); the scope, Cloudflare only with the origin firewalled to
Cloudflare's ranges, chosen by the owner from the options offered.
**Deciders:** repository owner
**Amends:** ADR-0033 (the DuckDNS site no longer runs beside the split hosts), SPEC F13.AC5
and F13.AC9 (SPEC §11 row 46); RUNBOOK §1, §6, §7, §8, §8a; RISKS R31, R32
**Relates to:** ADR-0012 (deployment topology), ADR-0026 (host baseline), F13.AC6

---

## Context

ADR-0033 added `go.soliton.in` (links) and `tracelet.soliton.in` (dashboard) behind
Cloudflare and kept `tracelet.duckdns.org` running beside them, so nothing broke while the new
hosts were proven. They are proven (2026-12-15: Full (strict), sign-in, email, capture). What
DuckDNS still costs:

- **A second way in.** Ports 80 and 443 are open to the whole internet (the GCP rules
  `allow-https-443`, which has no target tag and so applies to every instance,
  `allow-http-https`, `default-allow-http`, `default-allow-https`). Anyone can reach the
  origin directly, bypassing Cloudflare (RISKS R31); Caddy's gate answers 404 on the split
  hosts, but the DuckDNS site serves the whole dashboard to anyone.
- **A token and a cron job on the VM** (`/etc/tracelet/duckdns.curl`,
  `/etc/cron.d/tracelet-duckdns`) for a name nothing should use any more.
- **Two dashboard origins** in the CSRF allow-list and two names in every check.

## Decision

1. **Caddy serves no main site under the edge profile `cloudflare`.** The block
   `{$TRACELET_SITE_ADDRESS} { import full_app }` moves out of the Caddyfile into
   `caddy/edge/direct.caddy`, so it exists only under `direct` (development, or a future
   deployment on a purchased domain without Cloudflare). Under `cloudflare` the only sites are
   the link host and the dashboard host.
2. **`TRACELET_SITE_ADDRESS` equals `TRACELET_DASHBOARD_HOST` under `cloudflare`.** The app
   builds `public_base_url`, the CSRF origins and its own-host list from the site address, so
   it must name a host Caddy serves. The api refuses to start in production when the profile
   is `cloudflare` and the two differ, and `tl up` / `tl deploy` check it before restarting
   anything.
3. **The DuckDNS updater is removed.** `deploy/host/duckdns-cron` is deleted; `tl host-setup`
   removes the cron file, the token file and its state file if they exist, and `tl host-check`
   warns while they remain.
4. **The origin accepts web traffic only from Cloudflare.** One GCP firewall rule,
   `tracelet-cloudflare-https`, allows `tcp:443` from Cloudflare's published IPv4 ranges (the
   same list as the Caddyfile's `trusted_proxies`) to instances tagged `tracelet-cf`. The VM
   gets that tag and loses `http-server` and `https-server`; `allow-https-443` is disabled
   (kept, not deleted, so it can be re-enabled in one command). Port 80 is closed:
   Cloudflare reaches the origin on 443 (Full (strict)), and the Origin CA certificate needs
   no ACME challenge. SSH (`default-allow-ssh`) is unchanged. The commands are in RUNBOOK §8.

## Consequences

- R31 is mitigated at the network: a scan of the VM's address finds nothing on 80 or 443.
  Caddy's gate stays as the second layer.
- **The dashboard is reachable only through Cloudflare.** If Cloudflare is down, or the VM's
  address changes after a stop and start (R32), the dashboard is unreachable until the DNS
  records are fixed. SSH stays the way in; `tracelet` CLI commands need no browser.
- **Old `tracelet.duckdns.org/r/...` links stop working.** The owner is starting fresh
  (ADR-0039), so no such link is expected to matter.
- When Cloudflare changes its ranges (rare; published at cloudflare.com/ips), three places
  change together: the Caddyfile, `caddy/edge/cloudflare.caddy` and the firewall rule.
  `test_caddyfile` already pins the first two to the same list.
- The `direct` profile is unchanged for development: `localhost` with Caddy's internal CA.

## Considered and declined

- **Keep DuckDNS as a back door for the dashboard.** It is exactly the bypass R31 describes,
  and it would keep the ports open to everyone.
- **Remove DuckDNS but leave the ports open.** Simpler, but every scanner on the internet
  keeps reaching Caddy; the firewall rule costs nothing.
- **A Cloudflare Tunnel instead of a firewall.** Hides the origin completely, but adds a
  container (about 30-40 MB) on a 1 GB box; declined in the same conversation for that reason.
