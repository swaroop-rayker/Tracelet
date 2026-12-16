# ADR-0040 — The Cloudflare edge (S8) counts only when it is in the visitor's country

**Status:** Accepted (2026-12-15). Reported by the repository owner ("Cloudflare's edge always
returns a Singapore location").
**Deciders:** repository owner
**Amends:** SPEC F4.AC5 (SPEC §11 row 48); RISKS R1; engine revision m3.4 → **m3.5**
**Relates to:** ADR-0005 (strict and advisory), ADR-0018, F13.AC6, CLAUDE.md invariants 5, 10

---

## Context

S8 turns the Cloudflare data centre that served a request (the colo in `CF-Ray`) into a
city candidate, with priors 0.85 country, 0.45 admin1, 0.2 city. RISKS R1 warned that routing
is not geography and asked for a measurement that was never run.

The first real traffic through `soliton.in` (2026-12-15) answered it: from the owner's PC in
India, `https://tracelet.soliton.in/cdn-cgi/trace` reports `colo=SIN` and `loc=IN`. On
Cloudflare's free plan several Indian ISPs are routed to Singapore. Every such visit got an
S8 candidate for **Singapore, SG** with a country prior of 0.85, against the databases'
India: at best a wrong-country loser in the evidence trail, at worst enough disagreement to
make the strict country and state abstain -- for the population the product exists for.

Cloudflare also sends `CF-IPCountry`, its own geolocation of the visitor's address, stored
as `visits.cf_country` and, like the colo, believed only from a verified Cloudflare peer
(F13.AC6).

## Decision

1. **S8 produces no candidate when the colo's country differs from `cf_country`.** The edge
   then says where the route went, not where the visitor is.
2. **Unknown or absent `cf_country` (`XX`, empty, missing) keeps the old behaviour**, so a
   zone with IP geolocation switched off loses nothing. `T1` (Tor) is a country mismatch and
   produces nothing.
3. `ENGINE_REVISION` becomes **m3.5** (CLAUDE.md invariant 10). Visits stamped m3.4 keep the
   meaning they had; re-inference applies the new rule.

`CF-IPCountry` itself does not become a candidate: a new source needs priors measured against
ground truth (F4.AC13), and the databases already cover the country.

## Consequences

- An Indian visitor served from SIN has no edge candidate, as on the free-subdomain path.
  Rule (a)'s "non-database corroboration" (F4.AC12) loses S8 for them; GPS and rDNS remain.
- When a later peering change brings them to BOM, MAA, BLR or DEL, S8 counts again by itself.
- R1's spike has a first data point; it stays open for the city-level question.

## Considered and declined

- **Drop S8 entirely.** It is the only webview-safe server-side metro hint when the edge is
  local.
- **A list of "foreign" colos per country.** Routing changes; Cloudflare's own country for
  the visitor is the authority already in every request.
- **Paid Argo routing** to bring Indian traffic to Indian colos. Not free (SPEC C6).
