# Changelog

All notable changes to PlaceRoot are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
semver as it applies to an MCP server: removing a tool or changing a
response shape is breaking, adding a tool is minor, loosening a filter or
fixing behavior is patch.

## [Unreleased]

## [0.13.0] — 2026-12-06

### Changed
- Pinned Overture release bumped `2026-09-23.1` → `2026-10-21.0` (#541) →
  `2026-11-18.0` (#551), with bundled file manifests, geocode index, and
  land-cover grid regenerated and the superseded sets removed.
- DuckDB 2.x: the dependency moves from `>=1.5.5,<2` to `>=2.0.1,<3` (#552).
  List lambdas use `lambda x: expr` instead of the removed arrow syntax (#548).
- Faster cold and warm queries (#553), for every install:
  - recreation-layer pruning, with places and recreation fetched in parallel;
  - routing reads WKB geometry directly, without `LOAD spatial`;
  - in-memory geocode tables.
- `resolve_place`: a trailing comma qualifier ("Taj Mahal, Agra") now bounds
  the search to that city, but only when it names one dominant locality.
  Region qualifiers ("Springfield, Illinois") and ambiguous city names
  ("Main St, Springfield") are left alone (#553).

### Added
- Optional native fast paths (#553). They need `placeroot_native`, built
  from source, which `uvx placeroot` doesn't install:
  - PMTiles v3 queries over Overture's official tile archives. They use
    bundled per-release root directories (`data/pmtiles-roots/`, now built
    by the `Regenerate release artifacts` workflow).
  - Rust isochrone and route search. A capped search reports
    `graph_truncated`, and a route that would exceed the tile cap falls back
    to the DuckDB path.
  - A Parquet row-group slicer that writes compact local files for DuckDB.

  These paths are on by default when the extension is installed:
  `PLACEROOT_PMTILES=0` and `PLACEROOT_FAST_S3=0` turn them off. Their caches
  count toward `PLACEROOT_CACHE_MAX_MB`.
- `PLACEROOT_HTTP_CACHE=1`: opt-in persistent HTTP range cache through
  DuckDB's `cache_httpfs` community extension, if it's installed locally.

### Security
- `placeroot_native` moves to `parquet` 60, which drops the `thrift` 0.17
  dependency (GHSA alert: excessive memory allocation on malformed Thrift
  input) (#554).

### Fixed
- `scripts/bump_version.py` read tools with stacked decorators (such as
  `@_upstream_errors`) as absent at the previous tag, so the site's "new in
  this release" chip listed `compare_areas`, `find_places` and
  `verify_claims` as new.

## [0.12.0] — 2026-10-19

### Changed
- Maintenance cadence. The project is now maintained quarterly: the
  staleness threshold `PLACEROOT_STALE_RELEASE_DAYS` defaults to 120 days
  (was 60) so a quarterly pin bump keeps the bundled accelerators matched
  between releases; the question gate and query corpus workflows run monthly
  instead of weekdays/weekly; dependabot opens one grouped PR per ecosystem
  per month; `SECURITY.md` states best-effort response rather than a one-week
  acknowledgement.
- Pinned Overture release bumped `2026-08-19.0` → `2026-09-23.1` (#494), with
  the three bundled artifact sets (file manifests, geocode index, land-cover
  grid) regenerated for it and the superseded sets removed. The canary's
  Manhattan brand-rate flag on this release was a denominator effect (59k new
  unbranded POIs; the branded count rose), not a value collapse.
- Canary field-coverage gate: a `*_non_null_rate` drop counts as a regression
  only when the absolute non-null count also fell, so a release that adds many
  unbranded places no longer reads as a brand collapse (#494).

### Added
- `Overture probe` and `Regenerate release artifacts` workflows
  (`workflow_dispatch`): the first explains a canary regression by diffing two
  releases on GERS id inside the probe bboxes; the second runs the
  docs/PIN.md pin-bump chore on Actions and pushes a `pin-<release>` branch.

## [0.11.0] — 2026-10-10

### Fixed
- `npx placeroot@<version>` now runs that exact PyPI version (this release):
  `npm/index.js` spawns `uvx placeroot==<its own package.json version>` instead
  of an unpinned `uvx placeroot`, which silently ran PyPI's latest. A guard test
  fails if the launcher stops reading its version from `package.json`.
- `pydantic` is declared as a direct dependency (this release); `server.py`
  imports it directly but it only arrived transitively through `mcp`.
- Question-gate name check ignores case, accents and punctuation (#500).
- Routing honours Overture's real `access_restrictions` mode enum (#502).
  `RESTRICTION_MODE_TOKENS` used `"motorVehicle"`, which is not an Overture
  `travelMode` value, so motor-vehicle restrictions were ignored for drive;
  drive now matches `{vehicle, motor_vehicle, car}` and cycle
  `{vehicle, bicycle}`, a truck/hgv-only ban no longer drops a street for
  cars, `allowed`/`designated` exceptions reopen a heading, partial
  `between` rules are ignored, a truncated graph keeps the nearest rows,
  null geometries are skipped, duplicate endpoint connectors both become
  nodes, graph pickles are loaded only from owner-only files, and
  `map_match` bounds its stitch search and validates coordinates.
- Concurrent cold routes for one area share a single graph build (#501); the
  in-memory graph LRU keeps the larger of two overlapping graphs; the disk
  lookup reads a sidecar index instead of unpickling every candidate;
  connected components are computed once per graph; autowarm yields to a
  foreground build.
- DuckDB `http_timeout` is set in seconds (this release): the setting is
  seconds in DuckDB ≥ 1.1, so the old `5000` was ~83 minutes rather than the
  intended fail-fast. Default 30 s, `PLACEROOT_HTTP_TIMEOUT_S` overrides.
  The do-nothing `enable_object_cache` is no longer set; `parquet_metadata_cache`
  is deliberately left off because it is path-keyed and this server rebuilds
  parquet files in place. `temp_directory` lives under the placeroot cache
  dir; `PLACEROOT_DUCKDB_MEMORY_LIMIT` caps DuckDB memory when set.
- DuckDB extensions already on disk load without reaching the extension
  repository (this release): `LOAD` is tried before `INSTALL`, and
  `PLACEROOT_DUCKDB_EXTENSION_DIR` points at a pre-populated directory.
- `find_places(limit=0)` no longer pages forever (#504): `limit` is clamped
  to at least 1 and a cursor is never emitted for a page that delivered no
  rows. The progress and trace middleware now amend the tool's own answer
  instead of the wire envelope, so `timing` and progress reach the agent;
  `compare_areas` checks list size before resolving; `resolve_map_url` is
  annotated open-world; `budget.fit_rows` is O(n); "don't have a car" counts
  as no car in verdicts; `render_map` filenames are unique.
- The resolve cache stores the un-truncated candidate list (#505), so a
  cached `limit=1` answer is not served to a later call asking for more
  rows. A comma-less trailing word is read as a region/country qualifier
  only when the head is a plausible name and the whole query is not itself a
  division ("West Virginia" and "New Mexico" stay whole, "Portland Oregon"
  still splits); name tiers fold accents, case and punctuation; explicit
  `country=` survives the degrade and fuzzy paths; prefix labels need a word
  boundary; per-query division lookups are memoised; alt/lang table builds
  are locked and use unique temp files.
- Tile cache directories include the data source (#503), so tiles cached
  from a mirror, a local extract and upstream for the same release no longer
  collide; tile COPYs use unique temp files; recreation rows that straddle a
  tile edge are returned once; division polygons get their own eviction cap;
  cache paths are quoted into SQL.
- Quarterly listings check no longer fails on Cloudflare Bot Fight Mode
  interstitials for placeroot.dev (#495). A `403` with `cf-mitigated:
  challenge` (the "Just a moment..." page) is treated as a false outage only
  when the same path still serves real HTML from `placeroot.pages.dev`; a
  plain origin `403` still fails the check. Package version remains 0.10.0.
- Per-client session state in `--http` mode (#508): the geocoder's last-city
  memory is kept per MCP session (bounded LRU), and preferences over HTTP are a
  per-session overlay on the host file. stdio behaviour is unchanged.
- `land_use`, `water`, `infrastructure`, `transit` and `buildings` return a
  feature that straddles a tile edge once, not once per tile, so totals and
  building summaries no longer double-count it (#509).
- First macOS/Windows CI run fixes (#512): geocode's local-table publish no
  longer fsyncs a read-only handle, which had broken every Windows divisions,
  alt-name and lang build since #505; `timezone_at` works on Windows, where
  `tzdata` is now a Windows-only dependency; the tile writer's `os.replace` no
  longer has a `PermissionError` window.

### Added
- Listed on [punkpeye/awesome-mcp-servers](https://github.com/punkpeye/awesome-mcp-servers)
  under Location Services ([PR #12190](https://github.com/punkpeye/awesome-mcp-servers/pull/12190)).
- `resolve_map_url(url, include_place=True)` MCP tool (#461): a pasted Google
  Maps, Apple Maps, OpenStreetMap or `geo:` link back to its coordinate, zoom
  and place name — parsed offline from the URL itself (`/maps/place/<name>/@lat,lon,17z`,
  the `!3d!4d` pin, `?q=lat,lon`, `?ll=`, Apple `?ll=`/`?q=`/`?address=`, OSM
  `#map=`/`?mlat=&mlon=`), with a Google short link (`maps.app.goo.gl`, `goo.gl/maps`,
  `g.co`) the one case that follows redirects over the network. No API key. A link
  that only names a place resolves through the place search (`resolved_via: "name"`);
  `include_place` attaches the reverse-geocoded address and admin chain. The keyless
  counterpart to Google's Maps Grounding Lite `resolve_maps_urls`.
- `compare_modes(from, to, modes=None, include_elevation=False, confirm=False)`
  MCP tool (#459): "should I walk, bike or drive from A to B?" in one call
  instead of three `route()` calls. The ends (same LocationRef forms as
  `from_to`) resolve exactly once, every requested mode routes between the
  same coordinates, and each mode gets one compact row (`distance_m`,
  `duration_s`, `duration_min`, optional `total_climb_m`/`total_descent_m`)
  — no path, no export. `fastest`/`shortest` name the winners (null when
  nothing routed) and `summary` is a deterministic sentence that says drive
  time has no live traffic. A mode that cannot be routed (`too_far`,
  `needs_confirm` with its ETA, `no_route`, ...) fails inline in its own row
  and never aborts the call; only end resolution fails the whole call, with
  `field: "from" | "to"` as `from_to` reports it. Joins the `routing` profile.
- `transit_stops_near(lat, lon, radius_m=800, limit=10, kind=None)` MCP tool
  (#453): nearest bus/rail/subway/tram/ferry stops, a filtered view over the
  same Overture base/infrastructure `subtype='transit'` rows infrastructure_at
  reads. Restricted to real, boardable stop classes (bus_stop, bus_station,
  railway_station, railway_halt, subway_station, tram_stop, ferry_terminal,
  aerialway_station) rather than the unfiltered layer, which is dominated by
  bicycle_parking and by platform/stop_position (OSM's per-geometry re-tagging
  of the same physical stop). Falls back to platform/stop_position rows, with
  a note, when zero stop-class rows are within radius; `kind` restricts to one
  class and rejects anything else with a bad_request naming the accepted
  values. No schedules, no live arrivals — Overture's base coverage is a
  static, OSM-derived conflation and carries neither.
- `geocode_intersection(street_a, street_b, city)` MCP tool (#448): locate where
  two named streets cross within a resolved city anchor. Reuses `geocode_address`'s
  anchor-resolution and USPS abbreviation normalization (Parkway/Pkwy, West/W,
  NW/Northwest, 5th/Fifth), extracts the walk graph around the anchor center, and
  returns intersection coordinates ordered nearest to the city center first (capped
  at 5) under one top-level `anchor` (the `geocode_address` shape). An unresolvable
  street returns empty results with an explanatory note rather than an error, and a
  graph that hit its segment cap says so with `truncated: true`.
- `Graph.name_between` now answers on every street graph, shapeless walk graphs
  included (#448), and the on-disk walk-graph format is bumped to 3 so graphs
  persisted by earlier releases (no edge names) are rebuilt rather than served.
- `avoid` on `route` and `from_to` (#425): `avoid=["motorway"]` (and/or
  `"trunk"`) keeps a drive off those road classes and their on/off ramps —
  the "no highways" ask Google Directions, Mapbox and Valhalla all answer
  and PlaceRoot could not. It is an overlay on the mode's own class
  exclusions at graph-build time, so an avoiding route builds and caches
  its own street graph: different avoid sets never share a graph in memory
  or on disk, and an avoid set that misses the warm cache is a cold build
  that the existing `needs_confirm` gate asks about. On `walk` and `cycle`
  it is a documented no-op (both already exclude motorways and trunks) —
  echoed back with an `avoid_note`, never an error, and reusing the plain
  graph rather than building an identical copy. An unsupported value
  returns `bad_request` listing the supported ones; if the avoided roads
  were the only link between the ends, the existing `no_route` answer comes
  back with its `try` naming the avoid set. Deliberately no toll or ferry
  option: Overture's road data carries no toll attribute anywhere (release
  2026-08-19.0 — verified over a motorway corridor: 1,019 motorway
  segments, none toll-flagged), and the graph is road-subtype only, so
  ferries are never routed over in the first place. Both docstrings say so
  plainly rather than letting an agent approximate either with
  `avoid=["motorway"]`. `optimize_route` is follow-up scope.
- `route` accepts LocationRefs (#419), finishing the rollout roadmap §4.1
  started: the two ends can now be given as `from`/`to` — each a
  `{"lat", "lon"}` dict, a GERS id, or a free-text place name — instead of
  `from_lat`/`from_lon` + `to_lat`/`to_lon`, so "drive from the Louvre to
  Gare du Nord" is one call rather than a geocode round-trip first. The
  four scalars keep working unchanged; mixing the two forms (or giving
  neither complete one) returns `bad_request` naming the choice, the same
  either-or wording `summarize_area` and `within_distance` use. Resolution
  is `from_to`'s, shared rather than reimplemented: plain-name pairs
  resolve in parallel, an ambiguous name returns `ambiguous_place` with
  candidates and the offending `field`, ends that resolve a city apart
  return `too_far` before any graph is extracted, and the answer's
  `from`/`to` blocks carry the name and id each end resolved to. `route`
  keeps its drive default (`from_to` is the same routing defaulting to
  walk). No new tool, so the tool count is unchanged.

- `find_places` gained `where` (#420): the search CENTER as a LocationRef —
  a `{"lat", "lon"}` dict, a GERS id, or a free-text place name resolved
  inside the server — so `find_places(where="Alamo Square, SF",
  category="cafe")` answers a named search in one hop, with every
  find_places filter, `detail` tier, and `within` reachability filter
  available to it. Mutually exclusive with `lat`/`lon` and with the area
  modes (`division_id`, `area`); either mix returns a `bad_request` naming
  the choice, in the same either-or wording `summarize_area`/`isochrone`
  use. An id/name `where` adds the standard compact `"resolved"`
  (`{name, id, lat, lon, matched_by}`) echo; a `{lat,lon}` dict adds
  nothing, and an ambiguous name returns `ambiguous_place` with
  candidates rather than picking one. `within.of` — already documented as
  defaulting to the search center — picks up a `where`-given center too.
  Additive: every existing call shape is unchanged.
- `optimize_route` gained `keep_order` (#423): the fixed-order multi-stop
  route every major routing surface ships (Google Directions `waypoints`,
  Mapbox multi-coordinate, OSRM `via`, Valhalla `locations[]`) and
  PlaceRoot had no answer for. `keep_order=true` skips the TSP and visits
  the stops exactly as given, returning the same `legs` / totals / `export`
  vocabulary the optimizing call already speaks — so an itinerary the user
  dictated ("bank, then school, then home") costs one shared street-graph
  build instead of the n-1 chained `route()` calls with re-typed
  coordinates it used to. Everything else is the same machinery: one
  extraction, one snap per stop, the same directed cost matrices and
  estimated-leg fallback. The response echoes `"keep_order": true` and
  `order` is then just `0..n-1`; `start_index` must stay 0 (the given order
  already starts where it starts) and `roundtrip` still chooses whether the
  last leg closes back to the first stop. Stop resolution is unchanged —
  `{lat, lon}`, GERS id, or name, with indexed `stops[i]` errors and
  `ambiguous_place` candidates.

### Fixed
- `resolve_place` with a city hint no longer runs geocode's division
  matching and anchored places fallback over the whole planet for the
  place half of the query (#476). The pin was applied only as a filter on
  the rows that came back, after the unconstrained pass had already found
  five "Marina Bay" neighbourhoods in the US for "Marina Bay Sands
  Singapore", anchored a places scan on Marina, California, retried five
  more cities on three continents, and queued California's places and
  base-theme tiles for background download — two cold European landmark
  resolves left 807 MB of Florida and California in the cache. geocode
  now takes the pin as a `near` constraint on every division pass
  (literal, alternate-name, variant, fuzzy) and uses it as the places
  anchor outright, so nothing outside the city-hint radius is ever a
  candidate and the speculative word splits never run; the radius
  post-filter stays as belt-and-braces. Without a pin, a split-derived
  anchor is now treated as the guess it is: its box's tiles are scheduled
  only once it has actually answered, never for a guess that lost. Cold
  "Marina Bay Sands Singapore" measured 9.3 s -> 3.7 s with only
  Singapore's tiles on disk afterwards, and — because the pinned fallback
  now finds the landmark itself — answers "Marina Bay Sands" (exact)
  instead of a nearby aesthetics clinic. No-hint queries are unchanged.
- `geocode`/`geocode_batch`/`resolve_place` now parse a trailing "City,
  Country" suffix (#457) — "Cambridge, United Kingdom", "Cambridge, UK",
  "Cambridge, GB" and "Cambridge, GBR" all resolve the UK's Cambridge and
  exclude its US namesake, where before the joined string matched no bare
  Overture division name and the query silently returned nothing. Also adds
  an explicit `country=` parameter (ISO 3166-1 alpha-2, alpha-3, and common
  aliases like "UK"/"USA" all accepted, case-insensitive) to all three
  tools for callers that already know the country; an unrecognized
  `country`, or one that disagrees with a country/region suffix parsed off
  the query itself, returns a structured `bad_request` naming both. A
  comma-suffix recognized as neither a region nor a country no longer
  falls through to searching the unmatchable joined string — it searches
  the base name with a note naming the unrecognized qualifier, and a
  recognized country with zero matches inside it degrades to an
  unconstrained search of the base name, also with a note, rather than
  returning an empty result either way.
- `neighborhood_verdict`'s "transit" need now also reads base/infrastructure
  `subtype='transit'` stops (#454), not just the places-theme
  `public_transportation`/`bus_station`/`train_station` categories: a
  ~2 km box around Dam Square, Amsterdam had 48 bus_stop + 5 subway_station +
  8 ferry_terminal rows in base versus 6 bus_station + 16 train_station in
  places, so a bus-served street with no rail nearby used to score "weak"/
  "unknown" and surface "the walk to the nearest transit stop at rush hour"
  even with a stop 100 m away. The need now resolves to the nearer of the
  places match and a bounded `transit.transit_stops_near` call at the same
  radius, and degrades to the places-only answer with a note (mirroring how
  an isochrone miss already degrades) if the base lookup fails.
- The `from`-keyword schema patch no longer hand-lists the parameters it
  republishes. `from_to`'s model dropped every parameter it forgot, twice
  (#328, #395); the shared base now dumps every declared field by name, and
  each model is checked against its function's real signature before it is
  published, so a parameter added to `route` or `from_to` without a matching
  field fails at startup instead of vanishing from `tools/list`.

### Changed
- `ruff format` is now enforced in CI (`ruff format --check .`) after a one-time
  sweep of 160 files; the sweep commit is listed in `.git-blame-ignore-revs`.
  Tool descriptions are byte-identical (`route()` keeps its docstring under
  `# fmt: skip`, since ruff re-indents docstring bodies). (#519)
- `resolve_named_place` runs its `resolve_place` leg speculatively beside the
  `geocode` leg, with shared-state writes deferred until the leg is used:
  a POI-shaped name costs 5 sequential rounds instead of 10.
  `PLACEROOT_SPECULATE_RESOLVE=0` restores the serial path. (#520)
- Deprecation notes only, no removals: `find_near`'s docstring now points
  at `find_places(where=..., category=...)` as the canonical form of that
  search (find_near stays as a thin alias), and `from_to`'s notes that it
  is `route()` with LocationRef ends and a walk default, with `route` the
  canonical routing tool (#420). Both tools keep their current schemas and
  behavior; the actual fold is a future breaking release.
- `optimize_route` now takes `confirm` and returns `needs_confirm` before a
  cold street-graph build, closing the last routing tool that could hang
  5–25 seconds without asking (#336's predict-then-ask pattern, #423).
  ONE gate for the whole call: every stop rides a single shared extraction,
  so it asks once, never once per leg. A warm or on-disk cached graph never
  asks, and a call that will fail before extracting anything (a span past
  the mode's cap, an unresolvable stop) still reports its own structured
  error rather than asking the user to confirm a build that would never
  happen.
- Heavy-theme first touch reads upstream directly with bbox pushdown and
  warms the tiles in the background, instead of COPYing a whole 0.125-degree
  tile inline under `conn_lock` (#510). `PLACEROOT_INLINE_TILE_COPY=1`
  restores the old inline COPY. The route widen-and-retry no longer re-pads
  an already padded radius.
- Named-place resolve runs fewer, parallel places scans: 3 instead of 4 per
  named-place query, 7 instead of 9 on an all-miss; top results are unchanged
  (#511).
- A route whose ends mix a name and a GERS id resolves both ends side by side,
  as plain-name pairs already did (#513).
- Read-only queries lease pooled DuckDB cursors instead of serializing on
  `conn_lock`, so concurrent read-only calls no longer queue behind one slow
  S3 scan. `PLACEROOT_DUCKDB_CURSORS` sets the pool size (default 8) (#514).
- Optional Rust accelerator `placeroot_native` for the routing graph build and
  Dijkstra (#515). Results are identical by construction, since the Python
  graph stays the source of truth. Pure Python is the default, and
  `PLACEROOT_NATIVE=0` disables an installed extension.
- Internal layout, public surfaces unchanged: `server.py`'s errors, reference
  resolution, middleware, confirm gating, schema patches and CLI moved into
  `_server_*` modules (#516), and `geocode.py` became the `geocode/` package
  (#517). `placeroot.server:main` and every `placeroot.geocode.<name>` still
  resolve.
- Build and CI: the test job runs on macOS and Windows as well as Ubuntu
  (#512). `site/placeroot.mcpb` is a build product that the release, deploy
  and Pages workflows build and verify, not a committed file. `mcp[cli]` is
  dropped, and `duckdb<2` and `mcp<3` guards are added.

## [0.10.0] — 2026-08-26

### Added
- `scripts/overture_canary.py` (#219) gained a field-coverage regression
  gate (#416): alongside pin-staleness and per-theme column presence, the
  weekly canary now scans 5 dense metro bboxes (Paris, Manhattan, Tokyo,
  Sao Paulo, Lagos) against both the pinned and the newest Overture
  release and compares places row count, addresses row count, and the
  non-null rate of `brand`, `confidence`, and `taxonomy.primary` (the
  category field `find_places` actually reads). A relative drop past
  `REGRESSION_TOLERANCE` (0.20, chosen just under OvertureMaps/data#546's
  documented median -21% brand-match collapse) on any metric fails the
  canary through the existing markdown-report/exit-1 channel, so a release
  that keeps every required column but silently guts the values behind
  them — exactly what #546 documented for Brazil, with no schema change at
  all — gets caught before the next pin bump adopts it. Skips the gate
  (with a note, not a failure) when the pin already is newest, or a probe
  fails to read; row-count-backed metrics skip below `MIN_ROWS` (50) on
  the pinned side rather than reporting a meaningless percentage off a
  tiny denominator. Script-only — no workflow/CI changes; the comparison
  and report-rendering logic is pure and covered offline in
  `tests/test_overture_canary.py` with synthetic numbers, same as the
  existing column-drift checks.
- `geocode_address`: an honest number-miss fallback and a `match` tier field
  (#414). A house number with no address point on an otherwise-matched
  street no longer just comes back empty — `results` now holds the
  street's real nearest known numbers bracketing the miss (below and
  above, or the 1-2 nearest when the miss is off one end of the known
  range), each row its own genuine coordinates, plus a note naming the
  miss and its neighbors. No coordinate is ever synthesized for the
  missing number — Overture's addresses theme is points only, so
  interpolating one (as Pelias/Nominatim do) would be invented precision;
  PlaceRoot discloses the gap instead. Every answer now carries an
  additive `match` field — `"exact"` (a number was asked for and found),
  `"nearest_number"` (asked for, missed, bracketed from the street's own
  points), or `"street"` (no number asked for, the dataset couldn't filter
  on one, or the street had nothing to bracket the miss with) — present
  whenever a street was scanned at all. **Response-shape addition**
  (additive; existing consumers are unaffected, an exact-number answer is
  byte-identical apart from the new field). The fallback costs one extra
  local DuckDB query, run only on a miss, against the same bbox/street
  parquet the exact-number scan already pulled through the tile cache —
  not a second remote scan.
- Result-language preference (#410, north-star: pelias/pelias#979 and #967;
  competitive: Nominatim's `accept-language`). A `lang` field (2-3 lowercase
  letters) on the stored `preferences()` document, plus a per-call `lang`
  override on `geocode`, `resolve_place`, and `place_details` (per-call
  wins). When Overture's `names.common` carries a language-tagged variant
  for the matched row, `name` becomes that variant and `name_primary` is
  added only when it differs from the primary — never invented or
  transliterated, and never a payload change when no variant exists or no
  `lang` is given. Divisions get a new small local `lang_names.parquet`
  table (materialized alongside #214's alt-name table, from the same
  `names.common` scan) so a lang lookup is one indexed join by the page of
  result ids, not a second scan; `place_details` piggybacks the variant
  onto its existing single-row places query as one extra column. Scoped to
  the four name-heavy answer tools this round — `find_places` rows (and,
  through it, `resolve_place`'s place-kind candidates) keep primary names,
  matching `find_places`' own documented scope line.
- `PLACEROOT_HOME=<city/area>` (#406, docs/ROADMAP.md next tier): a home
  region, resolved once lazily through the same geocode ranking and cached
  for the process, biases `geocode`/`geocode_batch`/`resolve_place` (and
  anything routing through the same ranking, e.g. `find_near`/`from_to`
  name resolution) toward it — kills the "which Springfield" class of
  ambiguity for a single-metro install. A *bias*, never a filter: a
  bounded score bonus (0.03 on `rank_score`'s ~0-1 scale, plus the matching
  tuple position in the internal sort key) only ever breaks a same-tier tie
  toward home — a genuinely better-ranked distant match still wins, and
  out-of-region results are never dropped from the answer. `geocode`'s
  reply carries a one-line disclosure note only when the bias actually
  changed the top result (computed by comparing the biased and unbiased
  winner on the same already-scored candidate list); no note otherwise. If
  the home text resolves, its tile cache is pre-warmed at startup the same
  way a city-scale resolve warms one, on a background thread that never
  blocks startup and respects the existing `PLACEROOT_CACHE=off` knob. No
  `PLACEROOT_HOME` set -> byte-identical ranking to before this change.
  MCP roots as a second config source (a client-published `placeroot.json`)
  is investigated but left a documented stub
  (`home_region.resolve_home_from_roots`): the pinned SDK
  (`mcp[cli]>=2.0.0`) only exposes server-side roots access from inside an
  in-flight request's session (`ServerSession.list_roots`), and that method
  is itself marked deprecated as of 2026-07-28 (SEP-2577) in this SDK
  version — threading an async, per-request, now-deprecated capability
  through the shared, synchronous ranking path every geocode/resolve_place
  call uses would mean contorting the architecture for a capability the SDK
  itself is walking back. `PLACEROOT_HOME` is the supported path.
- `plan_area_visit(area, interests, mode?)`, a seventh workflow prompt
  (docs/ROADMAP.md §3B, issue #405) — plans a visit around an area and a
  list of interests with the post-#398/#399 idioms: `search_categories`
  only for interest phrases that aren't already known slugs, one
  `find_places` scan with up to 5 category slugs and
  `group_by_category=true` (not one call per category), `optimize_route`
  over the chosen stops' GERS ids/names, then `render_map`. `mode`
  defaults from stored `preferences()` when omitted, walking otherwise.
  The final itinerary is compact (ordered stops, one line why each,
  total time) and surfaces trust tiers/trust_note honesty explicitly,
  since `optimize_route`'s own `verify_before_going` does not fire for
  id/name stops. Registered under every profile, like its six siblings;
  costs zero `tools/list` tokens.
- `union`/`intersect`/`difference` ops on `geometry_op` (docs/ROADMAP.md
  next-tier "Geometry set ops", #404) — Mapbox ships these as Turf tools
  and agents do use them; they were the tool's only "not implemented"
  ops. Each takes `geometry` + the new `geometry2` param (both Polygon or
  MultiPolygon) and returns `{"geometry", "area_km2"}`, computed via the
  DuckDB spatial extension already loaded for other tools
  (`ST_Union`/`ST_Intersection`/`ST_Difference` — the same machinery
  `area_suggest.intersect_sheds` uses) rather than a hand-rolled
  pure-Python clipper, since `geometry_ops.py` is deliberately
  connection-free by design. The result geometry passes through the same
  vertex-budget/simplify convention `buffer`/`convex_hull` already use — no
  unbounded coordinate dump. A genuinely empty result (a disjoint
  `intersect`, or a `difference` fully covered by `geometry2`) returns
  `{"empty": true, "note": "..."}`, not a null or zero-area geometry.
- Declared MCP `outputSchema` on all 42 tools (docs/ROADMAP.md §4 feature 3
  / §5.3) — the one MCP-conformance gap docs/benchmarks-vs.md conceded to
  Mapbox is closed. Hand-authored, not derived: every tool returns a bare,
  heterogeneous `dict` (a success shape or an `{"error", "detail", ...}`
  envelope), so the SDK's own return-type schema derivation produces
  nothing for any of them. `find_places`, `find_near`, `geocode`,
  `geocode_batch`, `resolve_place`, `from_to`, `route`, `isochrone`,
  `travel_time_matrix`, `distance_matrix`, `optimize_route`, and
  `data_version` get precise per-field schemas; every other tool gets the
  same honest generic envelope. Every schema is `{anyOf: [<success shape,
  additionalProperties: true>, <shared error envelope>]}`, so a real
  answer — success, error, or a degraded/needs_confirm variant — always
  validates; `tests/test_output_schemas.py` proves it against real calls
  over the committed offline fixtures, both server-side and through the
  real MCP client layer. Tool calls also now carry `structuredContent`
  (additive — a spec-compliant client requires it once a tool declares an
  outputSchema; the existing text `content` is unchanged), reparsed from a
  permissive pass-through model rather than validated against the
  published schema server-side, so a declared schema can never make a
  previously-working call fail.
- `try` hints on dead-end errors (docs/ROADMAP.md §4, next tier): a
  `not_found` from resolving a free-text name or a LocationRef GERS id
  (`from_to`, `find_near`, and every LocationRef-accepting tool — they all
  route through the same two internal helpers, `_resolve_named_place` and
  `_resolve_location_ref`) now carries a short machine-actionable `"try"`
  string naming the next move — e.g. `"resolve_place with near_lat/near_lon
  or city to disambiguate; or geocode for street addresses"`. `route`'s and
  `places_along_route`'s `no_route` (both points snapped, nothing connects
  them) carries a mode-tuned `"try"` — walk/cycle name the footpaths and
  pedestrian bridges drive cannot reach; walk's own hint stays a plain
  connectivity check rather than pointing at a nonexistent "more capable"
  mode. `resolve_place`'s existing `need`/`retry_with` sketch already
  covers its own no-match case, so it was left alone — the two errors serve
  the same purpose through different shapes, and adding "try" there would
  be redundant. Every other `not_found` site (a caller-supplied
  `division_id`/GERS id that doesn't exist, rather than a name that failed
  to resolve) was deliberately left unchanged — see the PR body's
  site → hint table.
- LocationRef, wave 2 (docs/ROADMAP.md §4.1): `distance_matrix`'s and
  `travel_time_matrix`'s `origins`/`destinations`, `meeting_point`'s
  `origins`, and `ground_location`'s and `within_distance`'s new `where`
  now accept the same LocationRef — `{"lat": ..., "lon": ...}`, a GERS id
  string, or a free-text place name — mixed freely inside a list, same
  conventions as wave 1: parallel resolution, indexed errors
  (`origins[i]: ...` / `destinations[i]: ...`), a compact `resolved` echo
  only for string entries, and a byte-identical answer for
  coordinate-only calls. The matrix tools' `resolved` splits into
  `{"origins": [...], "destinations": [...]}`, each present only when that
  side had a string entry. `meeting_point`'s per-origin `mode` stays a
  dict-only field (`{"lat", "lon", "mode"}`); a string origin always gets
  the default mode. `ground_location`'s and `within_distance`'s `where` is
  mutually exclusive with `lat`/`lon`, same as `isochrone`/`summarize_area`
  in wave 1. `route` gains a docstring pointer to `from_to` for name/id
  endpoints instead of its own `where` (it already has two coordinate
  pairs; `from_to` is the LocationRef-native route). `elevation_at`,
  `address_at`, `buildings_at`, `land_use_at`, `infrastructure_at`,
  `water_near`, `admin_lookup`, `changes_in_area`, `summarize_buildings`
  and `reverse_geocode` are deliberately not widened this wave — micro
  point-lookups where a geocode hop is rare and the schema cost per tool
  adds up. `within_distance`'s `max_distance_m` is now keyword-only with
  no default, so it stays a required, non-defaultable schema field even
  though `lat`/`lon` had to become optional to make room for `where` — an
  omitted `max_distance_m` is refused before the tool runs rather than
  silently searching a 0m window. `meeting_point`'s string origins now
  resolve in parallel (same pattern `_resolve_location_refs` already
  uses), not one name at a time, keeping a multi-person named-origin call
  inside the project's response-time budget.
- LocationRef, wave 1 (docs/ROADMAP.md §4.1): `optimize_route`'s `stops`,
  `compare_areas`'s `areas`, `isochrone`'s and `summarize_area`'s new
  `where`, and `from_to`'s `from`/`to` now accept a location as
  `{"lat": ..., "lon": ...}`, a GERS id string, or a free-text place name
  — mixed freely inside a list. Resolving a name/id no longer requires a
  separate `geocode`/`resolve_place` round-trip first. A string input adds
  a compact `resolved`/`from`/`to` echo (`name`, `id`, `lat`, `lon`,
  `matched_by`); a plain `{lat, lon}` input produces a byte-identical
  answer to before this change — no new keys. List parameters resolve
  their string entries in parallel and report the first failing index as
  `{"error": ..., "index": i, "detail": "stops[i]: ..."}` so the agent can
  retry that one argument; an ambiguous name still returns
  `ambiguous_place` with `candidates`, indexed the same way. `optimize_route`
  and `compare_areas` on named areas compare the same `radius_m` circle
  around the resolved point as a coordinate input would — polygon-accurate
  area comparison is a later wave. `route`, `distance_matrix`,
  `travel_time_matrix`, `meeting_point`, `ground_location` and the rest of
  the surface are out of scope for this wave; `find_near` and `from_to`
  are not deprecated.
- Stateless pagination cursors (docs/ROADMAP.md §4.4): a `find_places` or
  `find_near` answer that's truncated — either token-budget-trimmed, or
  because the scan stopped at `limit`/`MAX_ROWS` while more matching rows
  exist — now carries `cursor`, an opaque, self-contained token encoding
  `(query hash, Overture release, row offset)`. Pass it back with the same
  arguments to fetch the next page; a cursor for a different query (or a
  malformed one) returns `{"error": "bad_cursor", ...}` naming the
  mismatch, and a cursor issued against an older Overture release is
  honored anyway — served against the current release, with a one-line
  `note` that rows may have shifted, rather than failing the continuation.
  No server-side session state: correctness relies only on PlaceRoot's
  answers coming from a pinned, immutable release. `find_places`' point
  path gained a stable `id` tiebreak on its distance ordering (the division
  path already had one) so pages never overlap or skip on tied distances.
  Purely additive: `cursor` appears only on a truncated answer, and
  `truncated`/`omitted_count` keep their existing meaning for the
  budget-trim case; a scan that hits `limit` with more rows available is a
  second, previously-unsignaled kind of truncation that this also now
  flags (`truncated: true`, no `omitted_count` since the total isn't
  known). Name-fallback answers (`matched_by: alt_name`/`fuzzy`, #373)
  never carry a cursor — that pool is small and paginating it honestly
  isn't worth the complexity. `geocode`, `within_distance`, `water_near`,
  `changes_in_area` and other list tools are out of scope for this change;
  the new `placeroot.cursor` module is a standalone, reusable helper so
  they can adopt it later.
- Published input schemas now carry a JSON Schema `enum` plus a stated
  effective default for parameters whose valid values used to live only
  in prose: `mode` (every tool that takes one — `route`, `isochrone`,
  `from_to`, `travel_time_matrix`, `optimize_route`, `ground_location`,
  `places_along_route`, `neighborhood_verdict`, `preferences`), `prefer`
  (`route`, `from_to`), `op` (`geometry_op`), and `operating_status`
  (`find_places`). Runtime validation is unchanged — these stay plain
  strings, not `Literal`s, so an unsupported value still reaches the tool
  and returns its own structured self-correcting error (e.g.
  `unsupported_mode` with `supported: [...]`) instead of being rejected
  by schema validation before the call runs (roadmap docs/ROADMAP.md
  §4.3). Redundant value-listing prose was trimmed from several
  docstrings now that the enum carries it, keeping the net schema-token
  cost roughly flat.

- `find_places` gains `detail: "ids" | "compact" | "full"` and multi-
  category search (docs/ROADMAP.md §4.5). `detail="ids"` returns just
  `{id, distance_m}` — deliberately coordinate-free, for chaining an id
  into a batch lookup; `detail="compact"` returns `{id, name, category,
  lat, lon, distance_m, trust}`, where `trust` is a tier string
  (`"strong"|"ok"|"weak"|"unknown"`) derived from the exact same
  confidence/operating-status signals as `trust_note`'s prose (new
  `honesty.trust_tier`, alongside a payload-level `trust_legend` line so
  the tiers are self-explaining). compact keeps `lat`/`lon` so a composed
  `find_places` → `render_map` call still has coordinates to plot under
  the new default (#386); `detail="full"` is today's row, unchanged.
  Projection happens before the token budget is applied, so a smaller
  tier fits more rows per answer — the point of the feature.
  `categories: [...]` (up to 5 slugs, mutually exclusive with `category`)
  runs a checklist of several categories in one scan instead of one call
  per category, matched with the same substring/prefix semantics
  `category` already has; `group_by_category: bool` buckets the merged
  answer into `{category: [rows...]}`, up to `limit` rows per category
  from that same scan (a `row_number() OVER (PARTITION BY category ...)`
  window, not a second query per category). `detail` is presentation
  only — it is not part of a cursor's query identity, so a cursor issued
  under one detail tier continues correctly under another; `categories`
  (sorted for canonicalization) IS part of a cursor's identity, same as
  `category`. Grouped answers (`group_by_category=true`) never carry a
  cursor — each category is already `limit`-bounded from one scan; page a
  single one further with `category=<slug>` instead.
- `find_places` gains `within: {minutes, mode?, of?}` (docs/ROADMAP.md
  §4.2/§6E) — reachability-filtered search against the real street graph,
  not a radius guess: keeps only results inside the street-graph area
  reachable in `minutes` by `mode` from `of` (default: the search center;
  required — a `LocationRef` — in `division_id`/`area` mode, since there's
  no single center point there). Filtering happens in SQL
  (`ST_Contains` against the isochrone polygon, replacing the radius
  circle entirely — `radius_m` is ignored when `within` is set) so it
  composes unchanged with every existing filter, `detail` projection,
  cursor pagination, and `group_by_category`. A cold street graph returns
  `{"error": "needs_confirm", ...}`; retry with the new `confirm: bool`
  once the user agrees to wait (reuses the same gate `route`/
  `suggest_areas` already use). `of` given as a GERS id or name adds a
  compact `resolved` echo; the answer also carries a short honesty note
  naming the filter. `within`'s resolved `{minutes, mode, of lat/lon}` is
  part of a cursor's query identity, so a replayed cursor recomputes the
  same shed rather than trusting a stale one. Per-row travel minutes and
  an "excluded by radius but not by the shed" count were investigated and
  skipped for this PR (see the PR body) rather than shipped half-honest.

### Changed
- docs/ROADMAP.md's next-tier "Elicitation + sampling adoption" and "MCP
  roots as geofence" bullets corrected (#411): spec rev 2026-07-28 replaced
  server-initiated elicitation with Multi Round-Trip Requests (MRTR) and
  deprecated sampling and roots (SEP-2577; independently confirmed for
  roots while building #409). Investigated wiring MRTR into the
  `needs_confirm` cold-graph gates against the pinned SDK's
  `Resolve`/`Elicit` support (mcp 2.0.0) and stopped short of implementing:
  a `Resolve`-annotated parameter is dropped from the tool's published
  `inputSchema` and is always resolver-filled, so a capability-less client
  gets a hard `MCPError` instead of today's `needs_confirm` envelope —
  incompatible with keeping `confirm` client-suppliable for clients that
  don't support elicitation. No behavior change; docs-only.
- **Breaking: per-row batch errors now use the standard `{"error", "detail"}`
  envelope (docs/ROADMAP.md §4, next tier).** `geocode_batch`'s no-match
  rows changed from `{"query", "error": "no match"}` to `{"query", "error":
  "not_found", "detail": "no match for '...'"}`; `resolve_place_batch`'s
  no-match rows from `{"gers_id", "error": "not found"}` (note the space)
  to `{"gers_id", "error": "not_found", "detail": "no place matched GERS id
  '...'"}`; `reverse_geocode_batch`'s malformed-point rows from a bare
  prose string in `"error"` to `{"lat", "lon", "error": "bad_request",
  "detail": "<the old prose>"}`. An agent or downstream tool that
  string-matched the old bare `"error"` values (`"no match"`, `"not
  found"`, or the coordinate-range prose) must switch to checking `error
  == "not_found"` / `"bad_request"` and reading `detail` for the message.
  Row position/order and the outer `{"results": [...]}` shape are
  unchanged; only the value under each failed row's own `"error"` key
  moved to a machine-readable code plus a separate `"detail"` sentence,
  matching every single-call sibling's error shape.
- **Breaking: `find_places`' default answer shape changed.** Rows now
  default to `detail="compact"` instead of the full 13-field row (id,
  name, category, basic_category, operating_status, confidence, brand,
  has_website, has_phone, lat, lon, distance_m, trust_note) — an agent
  that read fields other than `id`/`name`/`category`/`lat`/`lon`/
  `distance_m` (e.g. `confidence`/`operating_status`/`brand`, or
  `trust_note`'s prose) must now pass `detail="full"` explicitly.
  Compact keeps `lat`/`lon` (unlike `ids`) specifically so the advertised
  `find_places` → `render_map` composition (#386) still renders under the
  default tier — ROADMAP §5.3's own output schema lists `lat`/`lon` as
  required row fields. This directly targets the token-efficiency
  benchmark's worst number: the committed `nearest_coffee` scenario drops
  from 811 to 470 response tokens, and the generic "1km, no filter"
  scenario from 824 to 463 (see `docs/benchmarks.md` /
  `docs/benchmarks-vs.md`, regenerated with this change). `find_near`
  passes `detail="full"` internally to keep its own existing projection
  working unchanged — it does not gain a `detail` param of its own in
  this PR (noted as follow-up scope). `find_places`' schema surface grew
  by 816 tokens (1692 → 2508) to publish `detail`/`categories`/
  `group_by_category`; the whole-install schema total moves from ~25,097
  to ~25,913 — a one-time cost that a single subsequent call already
  earns back given the per-call savings above.
- **Behavior change:** `from_to` and `travel_time_matrix` now consult the
  stored `mode` preference when `mode` is omitted, the same as `route`,
  `isochrone`, `optimize_route`, `ground_location`, and
  `places_along_route` already did. Previously both hard-defaulted to
  `"walk"` regardless of any stored preference, because their `mode`
  parameter defaulted to the literal string `"walk"` rather than `None`
  — `preferences.resolve_mode()` only consults the stored value when the
  caller's argument is `None`. An explicit `mode` argument still always
  wins.

### Fixed
- `from_to`'s published schema (the `FromToArguments` monkeypatch) used to
  silently drop `include_path`, `include_elevation`, and `prefer` even
  though the function has always accepted them — an agent reading the
  schema had no way to discover those three capabilities. All three are
  now published (docs/ROADMAP.md §4.3).
- `isochrone`'s concave boundary trace no longer collapses on sparse or
  evenly spaced street graphs (#389). A grid cell finer than the graph's
  own node spacing dropped every reached node into a cell of its own, and
  isolated cells share no sides — so the "longest boundary loop" was one
  arbitrary cell's square: a plausible-looking, tiny polygon reported for
  a large reach. `concave_boundary` now measures how much of the occupied
  set sits in one connected component and coarsens its cells until they
  join up, falling back to the convex hull if they never do. On the
  committed benchmark fixture the same 15-minute walk goes from a 0.02 km²
  sliver to a 2.9 km² walkshed; on a 300 m lattice, from a single 60 m box
  to the full 2.4 km span.
- Benchmarks re-captured accordingly: the published `isochrone_15min`
  answer size rises from 205 to 540 tokens, because the old number
  measured the degenerate polygon rather than a real one. `docs/benchmarks-vs.md`
  now says so beside the row instead of quietly booking the difference as
  efficiency.

## [0.9.9] — 2026-08-23

### Fixed
- Packaging: the published 0.9.8 wheel (42.7 MB) and sdist (87 MB) carried
  the *previous* Overture release's bundled artifacts alongside the pinned
  one — the pin bump added `2026-08-19.0`'s three artifact sets without
  removing `2026-07-22.0`'s, doubling every install for no benefit.
  Pruned: 0.9.9 installs at roughly half the size, with identical
  behavior (`bundled_artifact_release()` only ever reads the newest
  release present in all three sets).
- The same duplication pushed `site/placeroot.mcpb` to 42.8 MiB, over
  Cloudflare Pages' 25 MiB per-file limit, so every site deploy failed
  from the pin bump until it was pruned — the one-click Desktop Extension
  download and the site's version copy were stuck on the previous release.
  `docs/PIN.md` now requires deleting the superseded sets in the bump PR,
  and `tests/test_mcpb_bundle.py::test_site_bundle_fits_the_pages_file_limit`
  fails at merge time rather than after a tag.
- `Prepare Release` re-syncs `npm/README.md`: the version bump rewrites
  README's version-pinned links, which left the generated npm copy stale
  and failed the workflow's own verify step.
- `score_locality`'s requirement matching requires lexical-band confidence,
  so `search_categories`' embeddings tail (#356) — which matches almost
  any text at a deliberately low confidence — can no longer put a graded
  score behind a phrase the taxonomy never really matched. Unmatched text
  stays `measurable: false`, as #349 intends.

## [0.9.8] — 2026-08-22

### Added
- `suggest_areas`: inverse area search (#305 — #348/#349/#350). "Where
  within 25 min by bike of my office has parks and groceries?" — each
  anchor's isochrone shed, intersected when there are several (an area
  reachable from only one anchor is excluded), partitioned into candidate
  localities (`divisions_in_polygon`) and scored against free-text amenity
  requirements: exact/hierarchy category matching (never substring),
  0-1 scores with one-line reasons, and subjective asks ("quiet", "safe")
  returned `measurable: false` instead of silently scored. Stable GERS ids
  in results chain into `admin_lookup`/`summarize_area`; the same
  confirm/`needs_confirm` gate as `route` protects cold graph builds.
- `changes_in_area`: what opened and closed here between two Overture
  releases (#309 — #375/#376/#377). Live release enumeration, a GERS
  id-diff core (appeared / disappeared / changed places), and a ranked
  compact digest with honest framing that a disappearance may be
  delisting or dataset cleanup, not a closure.
- `verify_claims` + the `verify_listing_claims` prompt (#316): grade a
  listing's spatial claims ("8 min to the metro", "shops on the doorstep")
  against real routing and places data — confirmed / stretched / false /
  unverifiable, claimed vs measured. Category targets match exact
  taxonomy (with descendants), never substring — "park" does not confirm
  off a parking garage.
- `meeting_point`: travel-time-fair meeting spot for 2-5 people, each with
  their own mode — minimizes the worst-off participant's routed time,
  tie-broken by spread then total, returning ranked candidate venues with
  per-person times (#306).
- `elevation_at`: keyless ground elevation from Copernicus GLO-30 (~30 m),
  read straight from public cloud COGs — null with a note where there is
  no coverage (#358).
- `ground_location`: single-hop point grounding — where (reverse geocode),
  surroundings (500 m area summary), reach (isochrone stats), and the
  nearest named places, each section degrading independently to a note
  (#362).
- `geometry_op`: the offline geometry toolkit as one compact tool —
  buffer, centroid, area/length, point-in-polygon and friends over
  caller-supplied geometry, antimeridian- and pole-safe (#361).
- `render_map` explains, not just plots: point `class` + `legend` give
  pins contrasting colors and an on-page legend box (#367); shape
  `role: "shed"/"outline"`, `label`, and `callout` style and annotate
  polygons (#368); and composed tools now emit that vocabulary
  themselves — `compare_areas` (verdict mode) and `meeting_point` attach
  a `map` payload mirroring `render_map`'s own arguments, so
  `render_map(**result["map"])` renders the tool's argument in one call
  (#369).
- `compare_areas` priorities: weight the comparison by stated criteria
  ("parks matter double") and get an honest verdict — exact/hierarchy
  category counts, never substring, and a null verdict when the data is
  too degraded to score (#304).
- `search_categories` understands phrase intents ("fix my cracked phone
  screen" -> `mobile_phone_repair`): a curated synonym lexicon plus a
  token-coverage lexical fallback, every row carrying `confidence` (#355).
- Typo-tolerant and alt-spelling POI name search: fuzzy matching
  (Jaro-Winkler-gated) and locale alternate names extend `find_places` /
  `geocode` name lookups without leaking fuzzy rows into plain geocode
  results (#373).
- Quarterly listings-health check: a scheduled workflow probing the MCP
  registry entry (and that its version is not behind the repo), the
  directory listings, and that `uvx placeroot` still installs — filing or
  refreshing an issue on drift, closing it when clean (#254).
- `route`/`from_to`: comfort-aware routing (#313). `include_elevation`
  attaches a compact climb profile (`total_climb_m`, `total_descent_m`,
  `max_grade_pct`, a downsampled `samples` array) sampled from the
  Copernicus GLO-30 reader (#358), bounded to at most 40 lookups per route
  and fitted to the token budget; missing DEM coverage is reported as an
  honest note, never a fake 0.0. `prefer="flat"` (walk/cycle only)
  reweights the search to trade distance for climb, using per-node
  elevations fetched for the extracted subgraph (bounded to 400 lookups);
  it falls back to plain-distance routing with a note when elevation data
  isn't reachable. Documented explicitly: `prefer="flat"` minimizes grade
  only — it is not a step-free, stroller-, or wheelchair-accessible mode,
  since Overture's transportation schema carries no step-count or
  kerb-ramp attributes to support that claim honestly.
- `search_categories` embeddings tail extension (#356): a bundled, static
  hashed n-gram embedding artifact (~300 KiB, no model/network/API key)
  extends the phrase-intent fallback from #355 to queries that share no
  word with any slug, path segment, or synonym at all ("somewhere calm to
  read for an hour" -> `library`). Blended in only at a confidence below
  every lexical band, so it fills slots the lexical tiers left empty and
  never outranks a lexical hit — measured on a 28-query held-out corpus:
  10/10 lexicon-covered control queries unchanged, long-tail hit rate
  8/18 -> 11/18, total 18/28 -> 21/28. Falls back cleanly to lexical-only
  if the artifact is missing.
- `travel_time_matrix`: routed travel time and distance between every
  origin and every destination (up to 5x5) in one call, by mode — a shared
  cached street graph with one Dijkstra per origin when the points fit one
  extraction circle, a per-pair `route()` fallback when they don't.
  Unroutable pairs come back as null cells with a note instead of failing
  the matrix (#360).

### Fixed
- `resolve_place` city-hint resolution prefers a locality/localadmin over a
  same-named region (so "Times Square New York" is not anchored on New York
  *state*), and division candidates are graded against the better of the full
  query and the city-stripped query. Famous landmarks with no divisions-theme
  row keep using the bundled alias table (`Heathrow Airport` added).
  `geocode()` general ranking is unchanged (placeroot #344, #345 / #346).
- Routing to a POI centroid inside a large campus (an airport terminal, a
  park) no longer fails with `no_graph_nearby` when the real road network
  sits just past the snap radius: `snap_to_graph` makes one widened pass
  (4x the radius) for a usable-component node when everything closer is a
  tiny disconnected fragment. Measured at Austin–Bergstrom: nearest
  main-network node 455m out, everything within 300m a 1–4 node
  service-road sliver. Genuinely off-network points still return the error.
- `from_to` resolves its two names in parallel for real: `_resolve_pair`'s
  workers used to serialize on the shared DuckDB connection lock, so the
  cold name-pair peek cost two full resolves back to back (measured 17.3s
  on the c15 corpus walk, ~9s after). Each worker now runs on its own
  cursor of the shared instance via `db.isolated_reads()` (#328).
- The query-corpus worker imports the server before starting a leg's
  clock: an MCP server pays module import once at startup, not per
  question, and route peeks were reporting ~1s of interpreter import as
  question latency.
- Confirm-path review (#338): a disk graph peek now parks the loaded graph
  in the in-memory LRU (no second unpickle on the follow-up `route()`);
  `from_to` parallel resolves copy the request progress context into each
  worker; a `confirm=true` cold graph build that exceeds 2x the advertised
  ETA (`GRAPH_BUILD_S`) returns `eta_exceeded` instead of hanging. Warm
  cache hits stay uncapped.

### Changed
- Pinned Overture release bumped to `2026-08-19.0`; all three bundled
  artifact sets (file manifests, geocode index, land-cover grid)
  regenerated against it — no schema drift (#372).
- The tool surface grew 34 -> 42 across this release's features; every
  count and schema-token figure in `docs/REFERENCE.md`, the READMEs, and
  the site was remeasured from the live registry (42 tools, ~24.4k
  schema-token full surface — subset profiles and `progressive` keep the
  same savings story).
- `server.json`'s registry description is count-free ("Grounds AI agents
  in Overture Maps open data — compact answers, no API key.") and a guard
  test keeps any tool count from rotting in it again (#366).
- Profile token table in `docs/REFERENCE.md` remeasured after #336 confirm fields: all 34 tools stay ~15,711; subset rows follow the same ruler (search ~7,113, core ~7,569). Catalog rows for `route`, `from_to`, and `warmup_city` now name `confirm` / `needs_confirm`, plus `status`/`progress` on long answers.
- Question-gate route ids go through `server.route` / `from_to` so a
  valid `needs_confirm` is outcome `ask`, not a 15s fail and not a
  wrong place. Cold t01/c15 without confirm is the peek; `--warm` is
  `confirm=true`. Same `--fail-on both` commands (#336).
- Profile token table in `docs/REFERENCE.md` remeasured from `list_tools()` after #335/#334: all 34 tools are ~15,458 (was ~15,434); subset rows and the 96% savings claim follow the same ruler.
- Name path (#329): parse a trailing city (or reuse the last good one) as
  `resolve_place(city=)`, cache last resolve in-process keyed by
  (normalized query, effective city/coords including the implicit last
  city), and run `geocode_batch` against one
  shared divisions name table plus a tiny alias list on the bundled
  stage-0 index. Famous one-word POIs no longer lose to a random exact
  division (Colosseum → Queensland, Ebisu → Shikoku). Wrong place is
  still a fail even at 200ms.

### Added
- `route`, `from_to`, and a first `warmup_city` ask before a hop we already know
  will take 15+ seconds: a cold street-graph build returns
  `needs_confirm` in well under 500ms with an honest 5–25s ETA unless
  the caller passes `confirm=true` after the user agreed to wait. A
  warm or cached graph never asks. Long answers also carry `status`
  and a short `progress` list so a host without a progressToken can
  still show what is happening (#336).
- `from_to` and `find_near`: named-place compose so a walk or an
  "X near Y" is one tool hop. Resolves names inside the server
  (A and B in parallel), reuses `route` / `find_places`, and refuses
  a city-apart pair before any continent graph is built (#328).
- Auto-warm on first city-scale resolve: a successful `geocode` /
  `resolve_place` / `resolve_area` of a locality (not a POI, street, or
  address) starts background tile prewarm through the existing
  `warmup_city` path. Walk street graphs persist next to tiles — not
  inside the tile LRU — and survive process restart. Tiles are not a
  built graph; the first walk still builds or loads one (#330).
- Question-level 15s ship gate: 20 corpus ids, cold then warm, clock on
  the whole user question (all hops). Fails on a wrong place and on
  timeout; 10s is a stretch column, not a fail. Weekdays 15:00 UTC
  (08:00 PDT / 07:00 PST);
  PR authors prove a change with `--smoke --warm --budget-s 15
  --fail-on both` (#331).
- `route` and `optimize_route` now return an `export` object: Google/Apple
  Maps directions links (URL schemes only — no API, no keys, no extra
  network), a GPX 1.1 document, and a printable stop list, so a Saturday
  plan leaves the chat as something navigable (#312).
- `render_map` writes a shareable one-pager: interactive map, composed
  verdict, per-stop details, and the required Overture/OSM attribution —
  one local HTML file, no hosting, no account, no network (#310). Pass
  `summary` for the verdict you want on the page; a short fallback is
  composed from the payload when it's omitted. The three workflow
  prompts now finish by calling `render_map()` so the user leaves with
  a file they can send.
- `neighborhood_verdict`: a composed life-decision report — location plus
  free-form household/mobility context in, a ranked verdict (strengths,
  weak points, one thing to verify in person) out. One pass over
  `summarize_area`, a multi-slug places scan, and `isochrone`; no new
  remote APIs. Also a thin `should_i_live_here` prompt that tells the
  agent to call it (#303).
- Persistent local preferences: state "I bike everywhere, I have a dog"
  once. Exposed as `placeroot://preferences` and a small `preferences`
  tool. Routing tools use the stored mode when you omit theirs; an
  explicit argument always wins. Nothing leaves the machine (#315).
- Optional `warmup_city` — a "get to know my city" first-session step that
  pre-caches a metro through the existing tile cache so the first real
  question is fast. Cold scans now carry an honest ETA on MCP progress
  notifications. A `get_to_know_my_city` prompt walks the same path
  (#314).
- Actionable place rows now include a `trust_note`: a short before-you-go
  line from existing confidence and operating status. Composed itineraries
  add `verify_before_going` naming the 1–2 weakest-confidence stops
  (#308, #323).

## [0.9.7] — 2026-08-15

### Fixed
- A polluted `sys.path` can no longer hijack PlaceRoot: the package is a
  regular package that resolves to exactly one directory, every data
  reader uses the traversal form instead of importing `placeroot.data` as
  a module, and `serverInfo` reports its version instead of an empty
  string. The field report was a Claude Desktop install where
  `find_places` failed with `No module named 'placeroot.data'` while
  every sibling tool worked (#293, #297).

### Added
- A privacy policy at placeroot.dev/privacy — no accounts, no telemetry,
  queries go straight from the machine to Overture's public S3 bucket,
  and the tile cache stays on disk. The policy ships in the README and
  the `.mcpb` manifest, the last gate the Claude connector directory
  requires of a local connector (#296).
- The motivation page is live at placeroot.dev/why-placeroot: what
  agents get wrong about maps, the two camps of existing tooling, and
  the evidence from the 148-question corpus (#294).

## [0.9.6] — 2026-08-14

### Added
- Official MCP registry listing: the ownership markers the registry
  validates (`mcpName` in the npm package, an `mcp-name` stamp in the
  PyPI description), and publishing it triggers the first automated
  listing at registry.modelcontextprotocol.io — every future release
  re-publishes the listing via GitHub OIDC with no stored credential
  (#289, #292).
- Pin bumps are mechanical: `scripts/bump_pin.py NEW_RELEASE` rewrites
  the pinned fallback, and `docs/PIN.md` maps everything else that moves
  with it — which artifacts regenerate, which historical measurement
  comments must not be touched. The weekly canary's stale-pin report
  points straight at the procedure (#290).
- Mirrors can check themselves: `mirror_theme.py --check-current`
  reports "mirror holds X, upstream is at Y", `--prune-releases` clears
  superseded releases (dry-run by default), and `docs/MIRROR.md` gains
  cron/Actions refresh recipes (#291).

### Fixed
- Error handlers stopped swallowing details they already had (#285).
- `search_categories` clamps its limit like every sibling instead of
  erroring (#286).

### Changed
- Docs caught up with what shipped (#287).

## [0.9.5] — 2026-08-14

### Fixed
- Ambiguous city names answered cleanly: 24 fresh phrasings — misspellings,
  filler words, partial names — each run cold in its own process. Five
  failures, four root causes, each fixed with a regression test. **24/24
  correct after** (was 19/24), every tool call under the 10-second cold
  target (#274, #276).
- "notre dame paris" no longer lands in Indiana: a longer name match now
  only wins between comparably prominent places — a small CDP can't
  outrank a world city.
- "harvard square cambridge" survives the third Cambridge: ambiguous
  city names contribute their namesakes as anchor alternates, searched
  in one UNION ALL statement that keeps each city's files prunable
  (8.9 s, right answer — versus 73.8 s for the OR-ed first draft).
- "plaza mayor madrid" picks the one in Madrid: `resolve_place`'s merged
  ranking gained a distance term when no division matches the whole
  query.
- "hoover dam" stops matching Adam Cox: the skip-redundant-scans gate
  now counts only geocode hits near the reference, and per-token
  searches skip feature nouns and the reference's own city word.

### Changed
- First release cut from the public repository: npm publishes behind the
  new `npm` environment gate and ships with `--provenance` again (#275).

## [0.9.4] — 2026-08-13

### Added
- Slow calls explain themselves: every scan is recorded with whether it
  was *bounded* (a bbox or id to prune on), `PLACEROOT_TRACE=1` logs the
  per-phase breakdown, and a response slower than `PLACEROOT_TRACE_SLOW_S`
  (default 10s) carries it as `timing` — the agent that waited gets the
  why with the answer. Offline invariant tests assert the shape of each
  tool's data access (a located query never scans unbounded), catching the
  bug *class* that latency sampling only ever caught one instance of.
- `resolve_place` takes `city`: the agent states the location it already
  knows instead of the server guessing it from map data alone. A hint
  bounds the search and never becomes the answer. Unresolvable-for-want-
  of-location replies carry `need: "location"` plus a `retry_with` sketch,
  and the server instructions state the division of labour.

### Fixed
- A dropped middle word no longer loses the place: "BASIS Silicon Valley
  Lower School" now finds BASIS *Independent* Silicon Valley Lower School
  (every-token matching in the places scan; 26.7s + empty → 5.5s + the
  right school). "school", "academy", "gym" and friends joined the
  feature-noun list, killing a 15.2s divisions scan that could only come
  back empty.
- "san jose airport" no longer anchors in Henan, nor "palo alto caltrain"
  in Leyte: leading word *pairs* are anchor candidates, name-prefix words
  (san, los, santa, new…) are refused as standalone anchors, and matching
  more of the query outranks a bigger population.

## [0.9.3] — 2026-08-13

### Added
- Release selection is artifact-aware: a newer Overture release is
  reported, not adopted, while the wheel's bundled artifacts (manifests,
  geocode index, land-cover grid) still match a current release — past
  `PLACEROOT_STALE_RELEASE_DAYS` freshness wins, loudly. `data_version`
  reports `artifacts: matched | unmatched`. Without this, every
  acceleration silently turned itself off on Overture's next monthly
  drop.
- The 137-query real-user-question corpus lives in `benchmarks/` with a
  cold runner and a weekly workflow gated on *correctness* — it exists
  because a per-tool timing matrix scored "Casablanca → Chile in 0.2s"
  as the best result in the suite.
- The banner is generated (`scripts/build_og_image.py`), wider (2.37:1),
  edge-to-edge, with the Vibe Mapper byline.

## [0.9.2] — 2026-08-13

### Added
- Every tool cold in **under 10 seconds** (was under 30): wheel-bundled
  stage-0 geocode index (+alternate names), a 0.1° land-cover grid built
  from Overture's own low-zoom cartography band, pin-first release
  resolution, manifest pruning everywhere, parallel + speculative
  `gers_lookup` enrichment, batched city-extent lookups.

### Fixed
- No `ORDER BY` on geometry-computed sort keys: a TopN whose key is
  `ST_Area(geometry)` defeats parquet late materialization (18.5s vs
  1.6s measured). Containment candidates rank client-side.
- Alternate-name matches keep their tier: "Casablanca" resolves to
  Morocco, not Chile; Cairo, Kyoto, Moscow, Vienna, Prague, Copenhagen
  and Beijing all settle correctly.
- Feature nouns ("Tower", "Center") can no longer anchor a query to the
  wrong hemisphere; cities outrank namesake states; anchored results
  break ties by distance ("Millennium Park Chicago" stopped answering
  from a suburb 31 km away).
- "221B Baker Street, London": 116.3s → 3.7s (one batched extent scan
  instead of one per candidate London).

## [0.9.1] — 2026-08-11

### Fixed
- `geocode_address` folds ordinal street numbers both ways — "350 5th
  Ave, New York" (and "350 Fifth Ave") now reaches NYC's "5 AVENUE"
  rows, "1 Street" reaches "1st St", with correct 11th/21st/103rd
  suffixes. A lone ordinal token never widens to a bare-digit prefix
  match, and the variant cap rises to 24 so four-token streets keep
  their abbreviated "W ... ST NW" branch.

## [0.9.0] — 2026-08-11

### Added
- Every tool answers a truly cold query — fresh install, uncached area,
  dense city — in **under 30 seconds**, most in single digits (worst case
  was 181s). The levers, each measured: wheel-bundled per-release
  file-extent manifests (108KB) so a bbox-bounded scan reads only the
  files its box intersects instead of paying a parquet-footer read per
  file per theme; finer tiles with first-touch synchronous
  materialization for the geometry-heavy themes (buildings 0.0625°,
  transportation 0.125°); one shared DuckDB metadata cache across every
  connection (cursors of one instance); DuckDB threads raised to 96 for
  the IO-bound footer passes (`PLACEROOT_DUCKDB_THREADS`); a staged
  divisions name-index build that defers admin chains to a background
  upgrade; and a startup metadata pre-warm covering every queried theme.
  `scripts/build_release_manifest.py` regenerates manifests when a new
  Overture release is pinned.
- Cold queries narrate themselves: when the client sends an MCP
  `progressToken`, slow phases — the direct S3 scan of a first query over
  a new area, each tile fetched by a synchronous cache warm — stream as
  `notifications/progress` messages instead of a silent spinner. Clients
  that don't ask for progress see no change.
- `PLACEROOT_CACHE_FETCH_CONCURRENCY` (default 2): background tile
  fetches are now bounded. Unbounded, a first query over a new area
  spawned one COPY per touched (theme, tile) — six at once with the
  recreation layer — and the answering scan starved for minutes behind
  its own cache warmers; measured first-answer latency over a two-tile
  NYC box went from 20+ minutes to well under a minute with the bound.
- Recreation layer, **on by default**: the places tools additionally read
  Overture's OSM-derived `base` theme (`type=land_use`, `type=land`) for
  the recreation areas that listings-derived data under-counts —
  playgrounds, parks, dog parks, nature reserves, beaches. ~2.5x the
  playground coverage (1,552 vs 674 across New York City), live, with no
  build step, no download and no hosting: it is one more scan of the
  release PlaceRoot already queries. Costs a second dataset scan per
  places query (tile-cached like every other read) and widens the failure
  surface to the base theme; set `PLACEROOT_RECREATION_LAYER=0` to
  restore the previous single-theme behavior exactly. A deployment that
  pins places to its own dataset (`PLACEROOT_DATA_PATH`, a mirror) without
  pinning `theme=base` skips the layer rather than reaching past that
  configuration to live S3 — set `PLACEROOT_DATA_PATH_BASE` to include it. Rows carry real
  GERS ids but no confidence or operating_status, and unnamed ones are
  returned with `name: null` rather than dropped. A place present in both
  themes is returned once (same category within 150 m — the richer places
  row wins), `place_details` labels layer rows `source_theme: base` and
  `gers_lookup` reports their real owning theme/type, an unreadable base
  dataset (e.g. a places-only mirror) degrades that branch instead of
  failing every places query, and unbounded lookups (`place_details` with
  no location hint, name-only geocode fallback) serve the layer from
  cached tiles or a pinned dataset rather than an unprunable live scan.
  `data_version` reports every degraded or skipped base type.
  See [docs/RECREATION.md](docs/RECREATION.md)
- `geocode_address`: street-level forward search — "1600 Amphitheatre
  Parkway, Mountain View" → coordinates, city-bounded and deduplicated
  (#225, #229)
- Overture release freshness: TTL-based re-discovery
  (`PLACEROOT_RELEASE_TTL_HOURS`, default 6h) instead of process-lifetime
  caching, a staleness signal in `data_version`
  (`PLACEROOT_STALE_RELEASE_DAYS`, default 60), and a weekly upstream
  canary workflow that opens/closes its own issue (#219, #238)
- Claude Desktop Extension bundle (`.mcpb`), built by
  `scripts/build_mcpb.py` and served from the site (#233, #239)
- `geocode`: guarded fuzzy fallback tier for typos (#215, #234); searches
  Overture's alternate names (`names.common`) (#214, #220); postcode-shaped
  queries return a centroid plus covering locality (#223, #226)

### Fixed
- `resolve_place` no longer loses to plain `geocode` on place queries:
  geocode's place-type hits merge into its candidates, the trailing-token
  anchor ranks namesake cities by prominence and searches alternate
  names ("Shibuya Crossing Tokyo" used to anchor on a Papua New Guinea
  division named Tokyo and return nothing), and place hits carry their
  Overture category
- `gers_lookup` reports a recreation-layer row's real owning theme/type;
  `place_details` labels such rows `source_theme: base`

### Changed
- README redesigned as a visual intro page: logo/OG banner header, nav
  links, grouped tool-family overview, collapsible per-client install
  configs; the full tool catalog, prompts/resources, and
  `PLACEROOT_TOOLS` details moved to `docs/REFERENCE.md`.
  `scripts/sync_npm_readme.py` now inherits the new sections and
  rewrites repo-relative links to absolute GitHub URLs for npmjs.com;
  the PyPI long description gets the same rewrite at build time via
  `hatch-fancy-pypi-readme`, so links and the banner image resolve on
  pypi.org too
- `geocode` ranking: prominence can rescue prefix matches; diacritic
  folding always runs (#221, #222)
- Divisions table carries bbox columns for city-bounded scans (#224, #228)
- Site: prompt-first install page with a Claude Desktop Chat/Code fork
  (#233, #235)

## [0.8.0] — 2026-08-08

### Added
- Progressive disclosure mode (`PLACEROOT_TOOLS=progressive`): a 3-tool
  meta surface (`placeroot_capabilities` + `placeroot_call`) that makes all
  29 tools reachable for ~550 schema tokens (#210, #211)
- MCP 2026-07-28 listing cache hints: `ttlMs`/`cacheScope` on `tools/list`
  and the prompt/resource listings (#209, #212)
- Head-to-head token benchmark against Mapbox MCP and the archived Google
  Maps reference server, with vendored, provenance-tracked snapshots
  (#208, #213)

### Changed
- Site install UX: one-click deeplinks; registry links demoted (#227, #232)
- `geocode`: the places fallback no longer anchors on stopword fragments
  (#216, #217)

### Fixed
- Cache eviction exempts non-tile support tables; a missing-table race
  degrades instead of erroring (#230, #231)

## [0.7.0] — 2026-08-08

### Added
- `optimize_route`: multi-stop ordering (exact small-TSP) over one shared
  street graph (#177, #190)
- `water_near`: hydrology proximity from Overture's base/water theme
  (#200, #201)
- `address_at`: nearest Overture address points to a coordinate (#188, #191)
- `route`: optional simplified path geometry via `include_path` (#161, #192)
- MCP resources: `placeroot://data-version` and `placeroot://categories`
  (#195, #198)
- MCP workflow prompts: `site_selection`, `compare_neighborhoods`,
  `plan_errands` (#194, #197)
- MCP tool annotations: `readOnlyHint` + human-readable titles on every
  tool (#193, #196)

### Changed
- The addresses theme now routes through the tile cache (#189, #202)
- `npm/README.md` is generated from the root README and drift-guarded
  (#203, #205)

## [0.6.0] — 2026-08-07

### Added
- `PLACEROOT_TOOLS` subset profiles: load only the tools an install uses
  (#182, #184)
- `gers_lookup`: resolve any GERS id across themes with related joins
  (#173, #181)
- `infrastructure_at`: Overture base-theme infrastructure near a point
  (#179, #180)
- `places_along_route`: corridor search between two points (#171, #176)
- Token-efficiency benchmark: measured per-answer and schema-surface costs
  (#178, #183)
- Registry distribution artifacts: `server.json` (official MCP registry)
  and `mcpb/manifest.json` (#172, #174)

### Changed
- Releases bump the site with the package and are gated on the two agreeing
  (#170, #175)

## [0.5.0] — 2026-08-07

### Added
- `route`: shortest-path distance and duration between two points on a
  street graph built from Overture transportation segments (#160, #162)
- `land_use_at`: land use / land cover classification at a point (#167, #168)

### Fixed
- `find_places`: ILIKE wildcards escaped; `operating_status` validated
  before the schema gate (#165, #166)
- Coordinate inputs hardened: range validation and pole-query span clamp
  (#163, #164)
- Tile cache claims tiles before fetching in the sync path, closing a
  duplicate-fetch race (#158, #159)

## [0.4.1] — 2026-08-07

### Added
- Resolved division polygons persist to an on-disk cache (#152, #153, #155)

### Fixed
- Production site-deploy step (#157)

## [0.4.0] — 2026-08-07

Six new tools, richer `find_places`, and correctness fixes (#154). This
release and everything above it is fully traceable in the git log; the
0.1–0.3 summaries below predate the current history.

## [0.3.0] and earlier — 2026-08-06

- **0.3** — geocoding built on Overture's divisions/addresses themes,
  admin hierarchy lookup, area comparison, HTTP transport
- **0.2** — correctness and resilience: circular distance in SQL, honest
  counts, Overture release auto-discovery with a pinned fallback, the
  offline fixture test suite
- **0.1** — first tools: `find_places` and `summarize_area`
