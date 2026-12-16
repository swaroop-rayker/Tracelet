# ADR-0037 — An automated-traffic section on Visits, and people behind a VPN shown with people

**Status:** Accepted (2026-12-15). Requested by the repository owner ("add a separate visits
section for non-human visits -- bots, crawlers, agents, data centres -- and if the same human
visitor came through a VPN, show it in the human section; do not rename the existing
section").
**Deciders:** repository owner
**Amends:** SPEC F2.AC8, F9.AC1, F9.AC13 (SPEC §11 row 45); DESIGN §10.2
**Relates to:** ADR-0006 (visitor identity), ADR-0011 (rules-based classification),
ADR-0031 (mobile identity), F5.AC1, F5.AC7, F7.AC1, CLAUDE.md invariant 6

---

## Context

The Visits page lists visits with `include_automated=false`: crawlers, bots, spam, spoofed and
datacenter visits are left out, and the only way to see them is the classification filter.
The owner wants them as a section of their own.

A person who opens a link through a VPN or a privacy relay arrives from a hosting network, so
ADR-0011's precedence classifies the visit `datacenter` (rule: a hosting ASN or Tor exit),
and it disappears from the people list although it is the same person who visited yesterday
from their phone. Identity across networks exists: `fingerprint_id` (ADR-0006) is a keyed hash
of the device's canonical fingerprint **without** the network, which is what F5.AC7 already
uses to spot one device across several ASNs.

AI agents and assistants that fetch a link for a user -- `ChatGPT-User`, `Claude-User`,
`Perplexity-User`, `GPTBot`, `ClaudeBot`, `CCBot` and the like -- are not in the preview-fetcher
list, so they are classified by the generic rules, usually `bot` or `unknown`.

## Decision

1. **A list `audience` parameter** on `GET /api/v1/visits` and its export, in the shared
   filter (raw-only, so analytics endpoints that receive it answer from raw rows, ADR-0016):
   - `people`: every classification except the automated ones, **plus VPN-linked people**;
   - `automated`: crawler, bot, spam, spoofed and datacenter, **minus VPN-linked people**.
   Without it, `include_automated` behaves exactly as before. An explicit `classification`
   still narrows either audience.
2. **A VPN-linked person** is a `datacenter` visit with a `fingerprint_id` whose scores are
   within the classifier's human ceilings (bot <= 25, spoof <= 25, the defaults of
   `human_max_bot` and `human_max_spoof`), when **another visit with the same
   `fingerprint_id` was classified `human`** -- before or after it. Decided at read time by an
   `EXISTS` on the `(fingerprint_id, occurred_at)` index, so it is never stale and needs no
   migration. Every summary carries `vpn_person: true|false`; the row reads "Person · VPN".
3. **Classification, analytics and alerts are unchanged.** The visit stays `datacenter`:
   its location still abstains (the address is the VPN's, F4.AC12c), it never notifies
   (invariant 6, F7.AC1), and the charts' human share still counts classifications. Showing a
   visit with the person it belongs to is a reading of the evidence; acting on it as human
   would put alerts behind a fingerprint match, which is not proof of anything.
4. **AI agents are crawlers.** The preview-fetcher list gains the published user agents of
   AI crawlers and user-triggered AI fetchers (OpenAI, Anthropic, Perplexity, Common Crawl,
   Amazon, Apple, Meta, ByteDance, Cohere, Mistral, DuckDuckGo's assistant, and others),
   each named; their signal says `kind: ai_agent`. They are therefore `crawler`: never
   notified, excluded from people, and listed in the new section with their name.
5. **The Visits page gets a second section**, *Automated traffic*, below the existing
   *Timeline*, which keeps its title. Each automated row shows its class, the agent or
   network that makes it automated, and the same Details drawer. The page's filters and
   period apply to both sections.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Reclassify VPN-linked visits as `human` in the classifier | Alerts would fire on a fingerprint match through a hosting network; iPhones of one model share much of a fingerprint, so the match proves "a person", not "this person" |
| Link by `visitor_id` | It includes the network, so a VPN always changes it |
| Store a `vpn_person` column, set by the classify job | Stale in one direction: a VPN visit that comes **before** the person's first ordinary visit would never be linked without rewriting old rows |
| A separate page for automated traffic | The owner asked for a section of the Visits page |
| A new `agent` classification | An enum change across every chart, rollup and filter for what `crawler` already means: automated, named, never notified |

## Consequences

**Positive:** automated traffic is visible where visits are read, by name; a person on a VPN
stays with people, labelled as such; AI agents stop masquerading as unknown visitors.

**Negative, accepted:**
- The people section of Visits and the human share on Overview can differ by the VPN-linked
  visits; the row's label says why.
- Server-only visits have no `fingerprint_id` and cannot be linked; a VPN visit whose page
  never ran stays in Automated traffic.
- If the owner retunes `human_max_bot` or `human_max_spoof`, the VPN-person rule keeps the
  defaults until it is changed with them.
