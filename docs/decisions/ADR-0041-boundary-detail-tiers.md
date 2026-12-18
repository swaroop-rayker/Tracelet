# ADR-0041 — Map boundaries in detail tiers, from one shared topology

**Status:** Accepted (2026-12-17). Requested by the repository owner ("coastlines and borders
look jagged and under-detailed"), plan approved the same day.
**Deciders:** repository owner
**Amends:** ADR-0017 ("Zoom is limited to what the outlines can support (simplified to roughly
1 km)"); the boundary build of M5 (`web/scripts/build-boundaries.mjs`)
**Relates to:** ADR-0017, ADR-0020 (matching never reads these files), F6.AC1, F9.AC5, NFR6,
RISKS R16

---

## Context

Both maps (the Geography map and the geofence editor) draw Natural Earth 1:10m outlines from
two files built in M5. Measured on 2026-12-17:

- `countries.json`: Douglas-Peucker at 0.05° (about 5.5 km), then rounded to 0.01°. 54,615
  vertices, median segment 16.6 km; 928 of 2,437 rings are triangles, because a ring is kept
  while it has four positions. Eight small countries vanished altogether (Monaco, Macau,
  Nauru, Tuvalu, Tokelau, Anguilla, Bermuda, the US Minor Outlying Islands).
- `admin1/<CC>.json`: simplified separately (0.01°, rounded to 0.001°), ring by ring, with no
  shared edges, and drawn over the country file. The coast is stroked twice in the editor and
  three times on the Geography map, from different geometry: doubled lines and slivers.
- One detail level from zoom 1 to zoom 9: the editor's zoom 9 (about 300 m a pixel) shows
  segments of tens of pixels.
- Leaflet snaps every vertex to a whole CSS pixel and simplifies again at one pixel.
- Countries with parts on both sides of 180° (Russia, the US, Fiji, Kiribati, New Zealand) are
  fitted to the whole world.

Matching does not read these files (ADR-0020): region geofences match strict codes, shapes
match points. The editor maps a file's `code` (`IN.19`) to a catalogue key. The geometry is
display-only; codes and names are not.

## Decision

**One topology, four tiers, built offline and committed.**

1. **Sources**, pinned and checksummed:
   - Natural Earth 10m v5.1.2: countries in the India point of view, first-order divisions
     (public domain). Natural Earth has no point-of-view variant for divisions.
   - GeoNames admin1 names and places (CC BY 4.0), as today, only to assign codes and names.
   - OpenStreetMap land polygons, `land-polygons-split-4326` at full resolution (ODbL 1.0),
     for the close tier's coastline only. Their "simplified" product was tried first: its
     vertices near Mangaluru are 1.3 km apart (median), no finer than Natural Earth's.
2. **Shared edges.** Divisions and countries are built into one topology. A country is its
   dissolved divisions where they cover its point-of-view outline; otherwise (India, among
   others) its point-of-view outline, so the disputed borders are exactly what they are today.
   Coast and borders are then one set of edges, simplified once.
3. **Simplified after the topology is built**, in Web Mercator with weighted Visvalingam, so a
   tolerance is a fixed number of screen pixels at every latitude. Shared edges leave no gap
   or overlap, and mapshaper repairs the intersections simplifying introduces. Islands under about 2×2 px at a tier's deepest zoom are left
   out rather than drawn as triangles; a feature's last part is never dropped.
4. **Tiers**, each with an error of about one pixel at its deepest zoom:

   | Tier | Zoom | Content | Loaded |
   |---|---|---|---|
   | Low | 1–2 | every country, light | first (the editor opens at zoom 2) |
   | World | 3–4 | every country | from zoom 3 |
   | Country | 5–7 | one country and its divisions | when a country is picked, or zoomed into |
   | Close | 8–9 (the editor only) | one division (or a small country), OSM coastline | when zoomed in |

   A close-tier file over 300 KB compressed is split into groups of whole islands (Nunavut),
   so no file has an edge that is not a real coast or border.

   The close tier keeps Natural Earth's land and division borders and takes only the
   coastline from OpenStreetMap. OSM land outside Natural Earth's coast goes to the
   neighbouring division with the longest shared border; land touching none is left out
   rather than assigned by guesswork. Antarctica has no close tier.
5. **180°.** A feature with parts on both sides is stored contiguous (Fiji 177°E to 182°E), so
   it is drawn as one piece and fitted correctly. Antarctica is left as it is. *Since
   2026-12-18:* every layer is repeated a world over wherever the view shows it, not only
   features near 180° (ERRORS E113).
6. **Codes and names are frozen.** Every country code and every division's country, code and
   name in the M5 files is in a fixture; the build and a test fail if one goes missing.
   Taiwan's `CN-TW`, Kosovo within Serbia and the two `AU` features are kept as they are.
7. **Format and delivery.** TopoJSON, quantized, decoded by `topojson-client` (ISC). Files live
   under a content-versioned path, are precompressed (Brotli and gzip) by the build, and are
   served by Caddy with `max-age=31536000, immutable`.
8. **Drawing.** Areas are filled without a stroke; coast, international borders and division
   borders are one line layer, each edge drawn once, in today's colours and widths. Hover and
   selection are unchanged. A new tier replaces the old one only once it is drawn; if it fails
   to load, the old one stays. Boundaries are drawn on Leaflet's canvas renderer, one canvas
   per pane, from fractional pixel positions (SVG cost a path string and a DOM node per
   feature); files are fetched and decoded in a Web Worker, which parsing and decoding the
   world tier on the main thread had made a 121 ms long task.
9. **Attribution** gains "© OpenStreetMap contributors". The close-tier files, derived from
   OSM, are published under ODbL 1.0.

## Consequences

- The coast and borders match at every zoom; no triangles, spikes or doubled lines.
- The first payload must stay at or under the M5 baseline (272 KB transferred); a typical
  country's tier is targeted at under 300 KB compressed, and outliers are reported.
- About 14 MB is committed, as Brotli alone. The image build writes the plain and gzip copies
  beside it, so the Caddy image grows by about 100 MB; a browser fetches only the pieces in
  view.
- Two new packages: `mapshaper` (build only, MPL-2.0) and `topojson-client` (runtime, ISC,
  about 3 KB gzipped). Both are in the ARCHITECTURE dependency ledger.
- ODbL obligations apply to the close-tier files (RISKS).
- The OSM file is not versioned upstream: its SHA-256 and download date are recorded, and the
  build refuses a different file.

## Considered and declined

| Option | Why not |
|---|---|
| Lower the tolerances in the M5 script | Still no shared edges, no islands policy, one detail level for zoom 1 to 9 |
| geoBoundaries | A different source and licence per country; India's is 2011 (no Telangana, no Ladakh) and does not document its disputed areas |
| GSHHG coastline | LGPL, last updated 2017; OpenStreetMap is current |
| Natural Earth only at zoom 8–9 | A 1:10M generalisation shown at about 1:1M; still visibly angular |
| PMTiles / vector tiles | Leaflet has no vector-tile renderer; a plugin would replace the per-area hover, click and Geoman wiring |
| Splines or smoothing | Invents geography and pulls shared borders apart |
