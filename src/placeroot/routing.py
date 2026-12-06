"""Walking/cycling/driving isochrones from Overture's transportation theme.

Extracts a bounded street graph (segments -> connector nodes + edges)
around a point, runs Dijkstra out to a time budget, and returns the
reachable-node set as a polygon plus stats.

Node model: every connectors entry on a segment — endpoints (at == 0.0 or
1.0) and interior connectors (0 < at < 1, e.g. a mid-segment intersection
with another segment) — becomes a graph node. A segment with connectors at
[0.0, 0.4, 1.0] is split into two edges (0.0->0.4, 0.4->1.0). Overture's
`at` is a linear-reference fraction of the segment's *arc length*, not of
its vertex count, so an edge's length is simply
`abs(at_b - at_a) * segment_length_m` — no re-walking of the vertex list
is needed for length; a vertex list walk is only used to interpolate the
(lat, lon) of an interior split point for the node's coordinates. Because
node identity is keyed by the connector id, two segments that share only
an interior connector (a real-world crossing that isn't a shared endpoint)
now unify onto the same node and the crossing is routable.

Snapping: the origin doesn't just snap to the nearest node overall.
Overture data sometimes has small disconnected fragments (a short sidewalk
pair with no link to the rest of the graph) that can be geometrically
closer to the query point than the real street network. After building
the graph, snap_to_graph() computes connected components and prefers the
nearest node within SNAP_RADIUS_M whose component has at least
MIN_USABLE_COMPONENT_NODES nodes, skipping over closer nodes that belong
to tiny fragments (logged when this happens). If nothing within the snap
radius sits in a usable component, isochrone() raises NoGraphNearby, same
as when the graph is empty.

Modes (#38): "walk" (constant DEFAULT_SPEED_M_S), "cycle" (constant
CYCLE_SPEED_M_S, excludes motorway/trunk), "drive" (per-edge speed from
Overture's `speed_limits` column where present, else a class-based default
table — see DRIVE_CLASS_SPEEDS_M_S — excludes footway/path/steps/
pedestrian/cycleway). Each mode has its own extraction radius cap
(MODE_CONFIG[mode]["max_radius_m"]). Walk mode ignores one-way; cycle and
drive respect it via `access_restrictions` (real Overture: a list of
structs with access_type ["allowed"|"denied"|"designated"] and an optional
`when.heading` of "forward"/"backward" naming which direction, along the
segment's digitization order, is restricted) — a one-way segment becomes a
directed edge instead of two. Graph.add_edge's `directed` flag threads
this through; dijkstra doesn't change at all, since it already only
follows a node's *outgoing* adjacency entries.

Edge weight units: for walk/cycle (constant speed per mode), adjacency
weights are plain meters and dijkstra divides by the mode's speed_m_s at
query time — unchanged from the original design, and independent of which
speed_m_s a caller passes (so the graph itself is speed-independent and
cacheable, see #39). For drive with no explicit speed_m_s override, the
per-edge speed varies (speed_limit or class default), so build_graph bakes
each edge's weight as `length_m / edge_speed_m_s` — already seconds — and
callers must invoke dijkstra with speed_m_s=1.0 for that graph.
Graph.weight_is_time records which convention a given Graph uses.

Polygon method (#36): reached nodes are bucketed onto a grid (cell size
max(60m, reached_radius/40)) and the boundary of the occupied-cell union
is traced (a simple square/marching-squares-style contour walk) and
simplified via simplify.py to the token budget — a much tighter fit around
concave boundaries (e.g. a river with one bridge no longer shows an
isochrone that floods across the water) than a convex hull, while still
always producing one valid, closed ring. Below CONCAVE_MIN_NODES reached
nodes (too few to bucket meaningfully) or when the boundary trace fails to
find a loop, isochrone() falls back to the convex hull, same as before
#36. Either way the *stats* (reachable node count, per-node distances) are
exact; only the drawn polygon shape approximates.

Graph cache (#39, #330): isochrone() reuses a previously-built Graph when
the newly-needed extraction area is fully contained within a cached
graph's (deliberately over-fetched) area, keyed by (release, upstream
source, mode, drive-speed-baking) — see _get_or_build_graph. The
in-memory LRU is 8 slots; walk graphs are also pickled next to tiles
(not inside the tile LRU) so a process restart loads instead of
rebuilding. Tiles are not a built graph. pickle.load from
PLACEROOT_CACHE_DIR is code execution for anyone who can write that
dir; format-version is not a safety boundary.

Graph size cap (#73, defense in depth): DRIVE_MAX_RADIUS_M bounds the
extraction *radius*, not the graph's node/edge count — a dense-enough urban
core within that radius can still pull a very large graph. build_graph caps
the number of segment rows it reads from upstream via MAX_GRAPH_SEGMENTS (a
LIMIT on the extraction query, so the cap stops the scan itself rather than
letting an unbounded result set be pulled and only noticing after the fact).
When the cap is hit, the returned Graph is marked truncated=True and
isochrone() surfaces that as a `truncated: true` top-level flag plus a note
in `stats`, so the result is honestly a partial graph rather than either an
unbounded one or a silent undercount.

Corridor search (#171): places_along_route() answers "what's on the way
from A to B" by keeping the node path of the same shortest path route()
computes (_dijkstra_path_to_target) and measuring find_places-style
candidates from the places theme against it — see that function for the
detour cost model.

Multi-stop ordering (#177): optimize_route() answers "what order should I
visit these 2-10 stops in". One graph extraction covers every stop —
accepted on the same straight-line span cap route() uses, sized from the
stops' smallest enclosing circle (see _stops_extraction_geometry) — all stops
snap into it once, and n target-less Dijkstras fill an n x n directed
cost matrix, which Held-Karp (solve_tsp) then solves exactly. Unroutable
pairs fall back to a flagged straight-line estimate rather than failing
the call.

Query layer: this module shares the package-wide connection, bbox
helpers, and schema probe (via db.py/geo.py); db.ensure_spatial() is
called explicitly here since this module needs the spatial extension.
"""

import heapq
import itertools
import json
import logging
import math
import os
import pickle
import stat
import struct
import threading
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path

import duckdb

from placeroot import (
    budget,
    cache,
    db,
    elevation,
    errors,
    geo,
    native,
    overture,
    progress,
    release,
    simplify,
)
from placeroot.errors import UpstreamUnavailable  # noqa: F401 - re-exported; see below

logger = logging.getLogger(__name__)

THEME = "transportation"

DEFAULT_SPEED_M_S = 1.4  # ~5 km/h walking pace
CYCLE_SPEED_M_S = 4.2  # ~15 km/h cycling pace
WALK_MAX_RADIUS_M = 5000.0  # walking isochrones never need to look further than this
CYCLE_MAX_RADIUS_M = 15000.0
DRIVE_MAX_RADIUS_M = 60000.0
RADIUS_BUFFER = 1.25  # street paths aren't straight lines; pad the extraction radius
MAX_POLYGON_POINTS = 100  # decimation cap before the token-budget pass (convex hull path)

SNAP_RADIUS_M = 300.0  # how far the origin may snap to reach a usable graph node
MIN_USABLE_COMPONENT_NODES = 5  # components smaller than this are treated as fragments

# Defense in depth against a dense-urban drive-mode extraction pulling an
# unbounded graph (radius alone doesn't bound density — a 60km DRIVE_MAX_RADIUS_M
# circle over a dense city core can contain far more street network than the
# same radius in a sparse area; a measured 10-minute drive already pulled
# ~40k nodes). MAX_GRAPH_SEGMENTS caps the number of segment rows build_graph
# will read from upstream via a LIMIT on the extraction query — cheaper than
# letting an unbounded scan build an unbounded in-memory graph and only
# noticing afterward. Chosen well above any real query (a segment yields at
# most a handful of nodes/edges, so 200k segments is a very large graph, on
# the order of a small metro area) but finite, so a pathological area can't
# grow the graph without limit. When the cap is hit, build_graph marks the
# resulting Graph truncated=True rather than silently returning a partial
# graph as if it were complete.
MAX_GRAPH_SEGMENTS = 200_000

# Build-time pruning tolerance (m) for the per-edge shape vertices a Graph
# retains so route(include_path=True) can follow the road instead of
# chording it — see _edge_shape. A vertex this close to the line its
# neighbours already draw is noise at street scale; keeping it would cost
# memory in every cached graph for detail no caller can act on.
GRAPH_SHAPE_EPSILON_M = 2.0

# Overture road classes a pedestrian cannot use. Everything else (footway,
# path, residential, service, tertiary, living_street, cycleway, steps,
# unclassified, unknown, ...) is treated as walkable.
EXCLUDED_WALK_CLASSES = {"motorway", "motorway_link", "trunk", "trunk_link"}

# Cyclists share the walk exclusions (freeways) but not footway/path/etc,
# which remain cyclable.
EXCLUDED_CYCLE_CLASSES = {"motorway", "motorway_link", "trunk", "trunk_link"}

# Drivers can use anything except pedestrian/cycle-only infrastructure.
EXCLUDED_DRIVE_CLASSES = {"footway", "path", "steps", "pedestrian", "cycleway"}

# Class-based fallback driving speeds (m/s), used per-edge whenever a
# segment's `speed_limits` column is absent/empty/unparseable. Deliberately
# conservative city-street guesses, not a claim of accuracy — real posted
# limits (read from speed_limits when present) always take precedence.
# Roughly: motorway ~97km/h, primary ~47km/h, residential ~29km/h.
DRIVE_CLASS_SPEEDS_M_S = {
    "motorway": 27.0,
    "motorway_link": 20.0,
    "trunk": 24.0,
    "trunk_link": 18.0,
    "primary": 13.0,
    "primary_link": 11.0,
    "secondary": 11.0,
    "secondary_link": 9.0,
    "tertiary": 9.0,
    "tertiary_link": 8.0,
    "residential": 8.0,
    "living_street": 4.0,
    "service": 5.0,
    "unclassified": 8.0,
}
DRIVE_DEFAULT_CLASS_SPEED_M_S = 8.0  # unknown/missing class, ~residential pace
DRIVE_FASTEST_CLASS_SPEED_M_S = max(DRIVE_CLASS_SPEEDS_M_S.values())

# access_restrictions `when.mode` tokens (Overture's travelMode enum:
# vehicle, motor_vehicle, car, truck, motorcycle, foot, bicycle, bus, hgv,
# hov, emergency — schema/transportation/segment.yaml) that count as
# "applies to this placeroot mode". A rule applies to a mode when its mode
# list intersects the mode's token set; an entry with no mode list at all
# applies to every non-walk mode (walk never consults restrictions).
#
# drive routes a plain car, so only the group tokens that contain cars
# ("vehicle", "motor_vehicle") plus "car" itself apply: a rule scoped to
# truck/hgv/motorcycle/bus/hov/emergency only says nothing about cars and
# must not drop or direct the segment for them (a truck ban on a residential
# street is the common case). cycle likewise honours "bicycle" and the
# all-vehicles group token "vehicle" (a bicycle is a vehicle; motor_vehicle
# is not a superset of bicycle).
RESTRICTION_MODE_TOKENS = {
    "cycle": {"vehicle", "bicycle"},
    "drive": {"vehicle", "motor_vehicle", "car"},
}

# `when` keys that make an access_restrictions rule conditional on something
# the router cannot evaluate (a time window, a purpose, a permit): see
# _oneway_allowed for how these are weighed against unconditional rules.
RESTRICTION_CONDITIONAL_WHEN_KEYS = frozenset({"during", "using", "recognized", "vehicle"})

MODE_CONFIG = {
    "walk": {
        "excluded_classes": EXCLUDED_WALK_CLASSES,
        "default_speed_m_s": DEFAULT_SPEED_M_S,
        "max_radius_m": WALK_MAX_RADIUS_M,
        "respects_oneway": False,
    },
    "cycle": {
        "excluded_classes": EXCLUDED_CYCLE_CLASSES,
        "default_speed_m_s": CYCLE_SPEED_M_S,
        "max_radius_m": CYCLE_MAX_RADIUS_M,
        "respects_oneway": True,
    },
    "drive": {
        "excluded_classes": EXCLUDED_DRIVE_CLASSES,
        "default_speed_m_s": None,  # None => per-edge variable speed, see DRIVE_CLASS_SPEEDS_M_S
        "max_radius_m": DRIVE_MAX_RADIUS_M,
        "respects_oneway": True,
    },
}

# route(): a per-mode straight-line-distance cap, rejected before any graph
# extraction is attempted. Deliberately conservative — real road distance is
# always >= straight-line distance, so a straight-line distance beyond a
# mode's cap can never produce a route worth extracting a graph for.
#
# This cap must be the TRUE, enforced limit, not just an advertised one:
# route()'s extraction radius is base_radius_m = max(straight_line_m / 2 *
# RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M), and build_graph refuses
# any radius beyond MODE_CONFIG[mode]["max_radius_m"] (the isochrone
# extraction cap). That radius cap binds *before* a hard-coded straight-line
# cap would if the two aren't derived from the same relation — e.g. walk's
# radius cap of 5km already rejects two points 7.6km apart, well under a
# naively-chosen 25km "cap". So instead of an independent constant, invert
# the radius relation to get the largest straight-line distance that stays
# within max_radius_m: straight_line_max = 2 * (max_radius_m - SNAP_RADIUS_M)
# / RADIUS_BUFFER. Deriving it this way keeps the two caps in sync
# automatically if MODE_CONFIG's radii ever change, and makes the
# straight-line check below and the base_radius_m > max_radius_m check
# below it equivalent (the latter becomes a redundant safety net that
# should essentially never fire, modulo floating point).
#
# The primitive both route() and optimize_route() enforce for *acceptance* is
# the SPAN of the input points — the largest straight-line distance between
# any two of them. For route()'s two points that is just their straight-line
# distance; for optimize_route's n stops it is the widest pair. Same rule,
# generalized, and it is the number the tool descriptions advertise.
#
# ROUTE_MAX_ENCLOSING_RADIUS_M is the two-point *radius* form of that same
# cap (half the span), kept because route()'s extraction radius is derived
# from it: enclosing_radius_m * RADIUS_BUFFER + SNAP_RADIUS_M <= max_radius_m.
ROUTE_MAX_ENCLOSING_RADIUS_M = {
    mode: (cfg["max_radius_m"] - SNAP_RADIUS_M) / RADIUS_BUFFER for mode, cfg in MODE_CONFIG.items()
}
ROUTE_MAX_STRAIGHT_LINE_M = {
    mode: 2.0 * radius_m for mode, radius_m in ROUTE_MAX_ENCLOSING_RADIUS_M.items()
}

# ...but acceptance and extraction sizing are NOT the same number once there
# are three or more stops. optimize_route sizes its single extraction circle
# from the stops' smallest enclosing circle (SEC), and for n >= 3 the SEC
# radius is bounded by Jung's theorem at span / sqrt(3) — an equilateral
# triple attains it — not span / 2 as for a pair. Capping the SEC radius at
# ROUTE_MAX_ENCLOSING_RADIUS_M would therefore quietly shrink the advertised
# span cap by a factor of 2/sqrt(3) ~= 1.155 for n >= 3: stop sets with a
# span just under the published cap (an isoceles triple with an apex angle
# past ~74 degrees, say) would be rejected outright even though route()
# would happily route every one of their pairs. So the span cap stays the
# acceptance rule, and the extraction radius gets this separate, derived,
# still-finite widened bound:
#
#   span_cap / sqrt(3) * RADIUS_BUFFER + SNAP_RADIUS_M
#     = 2 / sqrt(3) * (max_radius_m - SNAP_RADIUS_M) + SNAP_RADIUS_M
#
# i.e. an n >= 3 extraction may reach ~1.15x the mode's isochrone radius cap
# (walk 5.8km vs 5km, drive 70km vs 60km). Deliberate and bounded: it is the
# price of honoring the advertised span cap, and graph size stays bounded by
# MAX_GRAPH_SEGMENTS regardless. The flat 1% headroom absorbs floating-point
# noise plus the equirectangular projection distortion in
# _minimum_enclosing_center at low-to-mid latitudes, whose re-measured
# haversine radius can land over the exact planar Jung bound. That
# distortion is NOT bounded by 1% though — the projection's lon scale uses
# cos(mid-lat) while the true scale at each stop is cos(lat), a relative
# error of ~ tan(lat) * lat_extent/2 that reaches ~1.6% at 65N and ~2.8% at
# 75N over a near-cap drive span — so _stops_radius_cap_m adds a
# latitude-aware term on top of this constant; the dict below is the
# distortion-free (equatorial) bound.
JUNG_BOUND_HEADROOM = 1.01
STOPS_MAX_EXTRACTION_RADIUS_M = {
    mode: span_m / math.sqrt(3.0) * JUNG_BOUND_HEADROOM * RADIUS_BUFFER + SNAP_RADIUS_M
    for mode, span_m in ROUTE_MAX_STRAIGHT_LINE_M.items()
}
ROUTE_MIN_RADIUS_M = 500.0  # extraction radius floor, so very-close points still get a real graph
ROUTE_RADIUS_RETRY_FACTOR = 1.6  # widen-and-retry factor when the first extraction misses a path
# The retry factor is deliberately wider than GRAPH_CACHE_MARGIN (1.3): the
# first attempt already snaps and searches the whole margin-padded graph,
# so a retry that fit inside that padding would search the same graph
# again and find the same nothing. The retry is therefore always a fresh
# extraction — what it must NOT do is pad itself by the margin a second
# time (1.6 x 1.3 = 2.08x the base radius, 4.3x the base area); it is the
# last attempt, nothing larger follows it, so it is extracted at exactly
# its own radius (pad=False in _get_or_build_graph). The first attempt
# keeps the margin so nearby repeat queries hit the cache.

# optimize_route (#177): multi-stop ordering. The upper bound is what makes
# an exact solver affordable — Held-Karp is O(2^n * n^2) states, which at
# n=10 is ~102k state-transitions of pure Python (milliseconds), and the
# cost matrix costs n target-less Dijkstras over one shared graph. Two is
# the smallest input for which an "order" means anything at all.
OPTIMIZE_MIN_STOPS = 2
OPTIMIZE_MAX_STOPS = 10
# When a pair of stops is genuinely unroutable (disconnected components in
# Overture's road data, or a one-way maze), that matrix cell falls back to
# straight-line distance x this factor rather than +inf: an +inf cell would
# either crash the solver or silently push a legitimate stop to the end of
# the tour. 1.4 is the usual rule-of-thumb urban detour ratio (road distance
# over straight line for a Manhattan-ish grid is ~1.27-1.4); it is a labeled
# guess, never presented as a measured route — every leg that uses it
# carries "estimated": true and the response carries a note naming them.
UNROUTABLE_DETOUR_FACTOR = 1.4
# Nominal speed for the duration half of that estimate in drive mode, where
# there is no single mode speed (per-edge speed_limits/class defaults). The
# residential class default is the conservative choice: an estimated leg is
# a fallback across a network gap, not a motorway run.
ESTIMATED_DRIVE_SPEED_M_S = DRIVE_CLASS_SPEEDS_M_S["residential"]
# Two tours whose durations differ by less than this count as tied, and the
# deterministic lexicographic tie-break decides between them. A microsecond
# is far below any meaningful difference between two real routes and safely
# above the float-summation noise that separates a symmetric matrix's mirror
# tours (the same legs added in a different order).
OPTIMIZE_TIE_EPSILON_S = 1e-6

# Class-based road avoidance (#425): route()/from_to()'s avoid=["motorway", ...].
#
# Only the two freeway-grade classes are offered, and deliberately nothing
# else. Overture's road `class` is fully populated, so keeping a route off
# motorways/trunks is a filter this data actually supports. Two neighbours
# in the same feature family are NOT offered, because the open data does not
# carry them (release 2026-08-19.0, verified over a motorway corridor):
#   - tolls: road_flags has no toll attribute anywhere in the schema
#     (is_bridge/is_tunnel/is_link/is_covered/is_indoor/is_abandoned/
#     is_under_construction). Inferring "toll" from class would be a guess
#     dressed up as a filter, so there is no avoid="tolls".
#   - ferries: the graph is road-subtype only (build_graph's subtype_filter),
#     so a ferry is never routed over in the first place — nothing to avoid.
AVOIDABLE_CLASSES = ("motorway", "trunk")


def _avoid_expanded(classes: Iterable[str]) -> set[str]:
    """The full class set an avoid entry removes: the class and its _link ramps.

    A motorway_link exists only to get on or off a motorway, so avoiding
    "motorway" while still routing over its ramps would produce nonsense
    (a ramp to nowhere). This mirrors EXCLUDED_WALK_CLASSES, which already
    pairs each freeway class with its link.
    """
    return {cls for name in classes for cls in (name, f"{name}_link")}


def normalize_avoid(avoid: object) -> tuple[str, ...]:
    """Validate an avoid argument into a sorted, deduplicated class tuple.

    None (or an empty list) is (), the "no avoidance" case every existing
    caller takes. Raises ValueError naming AVOIDABLE_CLASSES for anything
    else — a non-list, a non-string entry, or a class outside the offered
    vocabulary — so the caller can turn it into a structured bad_request.
    """
    if avoid is None:
        return ()
    if isinstance(avoid, (str, bytes)) or not isinstance(avoid, (list, tuple, set, frozenset)):
        raise ValueError(
            f"avoid must be a list of road classes; supported: {list(AVOIDABLE_CLASSES)}"
        )
    classes = set()
    for entry in avoid:
        if not isinstance(entry, str) or entry not in AVOIDABLE_CLASSES:
            raise ValueError(
                f"unsupported avoid entry {entry!r}; supported: {list(AVOIDABLE_CLASSES)}"
            )
        classes.add(entry)
    return tuple(sorted(classes))


def _excluded_classes_for(mode: str, avoid: Iterable[str] = ()) -> set[str]:
    """The mode's own excluded classes, overlaid with the caller's avoid set."""
    return set(MODE_CONFIG[mode]["excluded_classes"]) | _avoid_expanded(avoid)


# Comfort-aware routing (#313): route()/from_to()'s prefer="flat" preference
# and include_elevation profile.
PREFER_FLAT = "flat"
SUPPORTED_PREFERENCES = frozenset({PREFER_FLAT})
# Elevation grade only changes how comfortable a route *feels*, not whether
# it's physically passable the way a one-way restriction does — driving
# doesn't get noticeably more or less "comfortable" over a grade the way
# walking/cycling does, so prefer="flat" is scoped to those two modes. This
# also keeps the reweighting math simple (see _dijkstra_path_to_target_flat):
# walk/cycle graphs always store plain length_m edge weights (only drive
# bakes per-edge time), so a climb penalty in meters composes with the base
# weight before either is divided by speed.
FLAT_PREFERENCE_MODES = frozenset({"walk", "cycle"})
# How many extra meters of "distance" one meter of uphill climb costs when
# ranking edges for prefer="flat" — the router will happily take a ~20x
# longer detour to avoid a meter of climb. Chosen to make climb the dominant
# factor for the modest grades city streets actually have (a few percent),
# without being so large that a single unavoidable meter of climb near the
# destination make the search behave as if that edge were disconnected.
FLAT_CLIMB_PENALTY_M_PER_M = 20.0
# Bounds the elevation-fetch cost of prefer="flat": at most this many of the
# extracted subgraph's nodes get a Copernicus lookup (elevation.py's own
# per-tile/per-block caching still applies on top, so a dense area pays for
# each DEM tile once regardless). A graph with more nodes than this samples
# an evenly-spaced, deterministic subset (see _node_elevations_for_flat);
# edges touching an unsampled node are ranked by plain distance, same as
# without the preference — never a fabricated elevation.
FLAT_MAX_ELEVATION_NODES = 400

# route(include_elevation=True): the elevation profile is sampled at up to
# this many evenly-spaced points along the route's node path — a single
# elevation.elevations_at() batch call (this cap sits under
# elevation.MAX_BATCH_POINTS), regardless of how long the route is, so the
# extra cost is bounded independent of distance_m.
ELEVATION_PROFILE_MAX_SAMPLES = 40
ELEVATION_PROFILE_MIN_SAMPLES = 2
# Reserve for the "elevation" envelope (stats fields) around the "samples"
# array, mirroring PATH_ENVELOPE_TOKENS/PATH_MIN_TOKENS below.
ELEVATION_ENVELOPE_TOKENS = 16
ELEVATION_MIN_TOKENS = 30

# places_along_route (#171): how far off the route a place may sit and still
# count as "on the way". CORRIDOR_MAX_DETOUR_M caps the caller's
# max_detour_m — the corridor bbox grows with it in both dimensions, so an
# unbounded value would turn a cross-town route into a metro-wide place
# scan. 5km is already far wider than any "on the way" question (it's a
# ~10km round-trip detour) while keeping the candidate box bounded.
CORRIDOR_DEFAULT_DETOUR_M = 1000.0
CORRIDOR_MAX_DETOUR_M = 5000.0
# Cost bound for the per-place corridor test, which is O(candidates x path
# segments) of pure-Python point-to-segment math. A long drive route can
# settle tens of thousands of nodes; scanning every one against every
# candidate is the only expensive part of this tool. Above this count the
# path is evenly subsampled, endpoints always kept.
#
# Since the test measures against the *polyline* through the retained nodes
# (not the nodes themselves), subsampling costs far less accuracy than it
# used to: what's lost is only the difference between the real path and the
# chords across the dropped runs. That error runs both ways — a chord can
# cut a corner the street actually takes, admitting a place the real route
# passes farther from, or bulge inside a curve and exclude one — and is
# bounded by how far the dropped nodes stray from their chord. On a
# city-scale route thinned to 1000 nodes that is metres against a
# max_detour_m measured in hundreds.
CORRIDOR_MAX_PATH_NODES = 1000
# One bbox over a whole route lets a dense stretch consume the entire
# overture.BBOX_MAX_CANDIDATES budget and starve the rest of the corridor:
# the SQL cap slices by the query's ORDER BY, not by geography, so 500
# alphabetically-early places clustered at one end can hide every match
# elsewhere. Instead the path is cut into this many chunks, each querying
# its own tight box with its own share of the budget, so coverage is
# spatially uniform and the scanned area is much smaller. Consecutive
# chunks overlap by one node, so every path *segment* lies wholly inside
# some chunk's box and no slice of the corridor falls between two boxes.
CORRIDOR_BBOX_CHUNKS = 20

CONCAVE_MIN_NODES = 8  # fewer reached nodes than this: convex hull is used directly
CONCAVE_CELL_MIN_M = 60.0
CONCAVE_CELL_DIVISOR = 40.0  # cell size ~= max(CONCAVE_CELL_MIN_M, reached_radius_m / this)

# A cell finer than the graph's own node spacing drops every reached node
# into a cell of its own, and isolated cells never share a side — so the
# boundary trace returns one arbitrary cell's little square instead of the
# shed (issue #389: a 300m-spaced lattice traced a single 60m box for a
# 3.2km reach). Real street graphs are irregular and dense enough that this
# rarely bites, but sparse rural networks and synthetic grids hit it
# squarely, and nothing about the failure looks like a failure downstream —
# it is a valid, plausible, tiny polygon.
#
# The signal is connectivity: measure what share of occupied cells sit in
# the largest 4-connected component, and coarsen (double the cell) until
# that share clears CONCAVE_MIN_CONNECTED_FRACTION. Measured on this repo's
# fixtures, healthy inputs score 0.70-1.00 and degenerate lattices 0.01-0.19,
# so 0.5 separates them with room on both sides and leaves every
# already-connected input bucketed exactly as before.
CONCAVE_MIN_CONNECTED_FRACTION = 0.5
CONCAVE_MAX_CELL_DOUBLINGS = 6  # 60m -> 3.8km; past that, fall back to the hull

GRAPH_CACHE_MAXSIZE = 8
GRAPH_CACHE_MARGIN = 1.3  # over-fetch factor so nearby repeat queries hit the cache

# On-disk sibling of the in-memory LRU (#330). Walk graphs survive process
# restart here; they are NOT tiles and must not live inside the tile LRU
# that evicts parquet. Path:
#   {cache_dir}/{release}/graphs/{mode}_{speed}_{shapes}_r{radius}_t{ty}_{tx}.pkl
# ...with an "_avoid-{classes}" suffix on a class-avoiding graph (#425).
# Own file-count cap, independent of PLACEROOT_CACHE_MAX_MB.
# 2: Graph grew _edge_names (#441) — a format-1 pickle would unpickle into
# an object missing the attribute and crash name_between; the bump makes
# old files a clean cache miss (rebuilt, then re-persisted as format 2).
# 3: _edge_names is populated on every graph, shapeless walk graphs
# included (#448). A format-2 shapeless pickle carries an empty
# _edge_names — it would load fine and then answer None to every
# name_between, so geocode_intersection would report every street in that
# city as unresolved until the release changed. Same remedy: a clean miss.
GRAPH_DISK_FORMAT = 3
GRAPH_DISK_MAX_FILES = 16
GRAPH_DISK_SUBDIR = "graphs"
GRAPH_DISK_AVOID_MARKER = "avoid-"

REQUIRED_COLUMNS = ["id", "geometry", "bbox", "class", "connectors"]
ESSENTIAL_COLUMNS = {"geometry", "bbox"}

EARTH_RADIUS_M = 6371000.0

# Thin aliases so tests and benchmarks can reach the shared db/geo
# helpers through this module; import db/geo directly in new code.
_conn_lock = db.conn_lock
_conn = db.shared_conn
_bbox_around = geo.bbox_around
_bbox_filter_sql = geo.bbox_filter_sql


# Widened snap pass (see snap_to_graph): when nothing usable lies within
# snap_radius_m, a node of a usable component up to this multiple further
# out still snaps. POI centroids inside large campuses (airport terminals,
# parks) sit hundreds of meters from the drivable network.
SNAP_FALLBACK_FACTOR = 4.0


class UnsupportedMode(Exception):
    def __init__(self, mode: str):
        detail = f"unsupported mode {mode!r}; supported: {sorted(MODE_CONFIG)}"
        super().__init__(detail)
        self.detail = detail
        self.mode = mode


class SchemaDegraded(errors.SchemaDegraded):
    """Same as overture.SchemaDegraded, just labeled for the transportation
    dataset — see errors.py for why the message text differs."""

    def __init__(self, missing: list[str]):
        super().__init__(missing, dataset="transportation dataset")


class NoGraphNearby(Exception):
    def __init__(
        self,
        lat: float,
        lon: float,
        radius_m: float,
        label: str | None = None,
        mode: str | None = None,
    ):
        """`label` names which input point failed, when the caller has more
        than the two route() has — optimize_route passes "stops[3]" so the
        agent learns which stop is off-network instead of only its
        coordinates. `mode` keeps the message truthful: this used to say
        "walkable" whatever the caller asked for, so a failed drive request
        reported a walking problem and sent the reader looking in the wrong
        place."""
        segments = {
            "walk": "walkable",
            "cycle": "cyclable",
            "drive": "drivable",
        }.get(mode or "", "routable")
        detail = f"no {segments} segments found within {radius_m:.0f}m of ({lat}, {lon})"
        if label:
            detail = f"{label}: {detail}"
        super().__init__(detail)
        self.detail = detail


class RadiusTooLarge(Exception):
    def __init__(self, radius_m: float, max_radius_m: float):
        detail = f"radius_m={radius_m:.0f} exceeds the {max_radius_m:.0f}m cap for this mode"
        super().__init__(detail)
        self.detail = detail
        self.radius_m = radius_m
        self.max_radius_m = max_radius_m


class RouteTooLong(Exception):
    """The straight-line distance between the two points exceeds the mode's cap.

    Real road distance is always >= straight-line distance, so this is a
    conservative reject: a straight-line distance beyond the cap can never
    produce a route we'd be willing to extract a graph for anyway.
    """

    def __init__(
        self,
        distance_m: float,
        max_distance_m: float,
        label: str = "straight-line distance",
    ):
        detail = f"{label} {distance_m:.0f}m exceeds the {max_distance_m:.0f}m cap for this mode"
        super().__init__(detail)
        self.detail = detail
        self.distance_m = distance_m
        self.max_distance_m = max_distance_m


def set_data_path(path: str | None) -> None:
    """Point the query layer at a local dataset instead of live S3. Tests only.

    Delegates to overture.set_data_path's per-theme+type override (issue
    #40) — the same mechanism buildings.py uses for its own type override.
    """
    overture.set_data_path(path, theme=THEME, type_="segment")


def _upstream_glob() -> str:
    # type_="segment" matches this module's upstream path
    # (theme=transportation/type=segment); overture._upstream_glob also
    # honors PLACEROOT_TRANSPORTATION_DATA_PATH as a fallback for this
    # theme specifically.
    return overture._upstream_glob(THEME, type_="segment")


def missing_columns(glob: str) -> list[str]:
    present = db.probe_schema(glob)
    if present is None:
        return []
    return [c for c in REQUIRED_COLUMNS if c not in present]


def _check_schema(glob: str) -> list[str]:
    missing = missing_columns(glob)
    essential_missing = [c for c in missing if c in ESSENTIAL_COLUMNS]
    if essential_missing:
        raise SchemaDegraded(essential_missing)
    return missing


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _cumulative_lengths_m(points: list[tuple[float, float]]) -> list[float]:
    """Cumulative haversine arc length (m) at each vertex, points[0] -> 0.0."""
    cum = [0.0]
    for i in range(len(points) - 1):
        lon1, lat1 = points[i]
        lon2, lat2 = points[i + 1]
        cum.append(cum[-1] + _haversine_m(lat1, lon1, lat2, lon2))
    return cum


def _point_at_fraction(
    points: list[tuple[float, float]], at: float, cum: list[float]
) -> tuple[float, float]:
    """(lat, lon) at arc-length fraction `at` (0..1) along points, per cum lengths.

    `at` is Overture's linear-reference fraction of the segment's *arc
    length*, not of the vertex index — so we walk the cumulative-length
    table to find which vertex pair straddles the target distance, then
    interpolate linearly within that pair.
    """
    total = cum[-1]
    if at <= 0.0 or total <= 0.0:
        lon, lat = points[0]
        return lat, lon
    if at >= 1.0:
        lon, lat = points[-1]
        return lat, lon
    target = at * total
    i = 0
    while i < len(cum) - 2 and cum[i + 1] < target:
        i += 1
    seg_len = cum[i + 1] - cum[i]
    frac = (target - cum[i]) / seg_len if seg_len > 0 else 0.0
    lon1, lat1 = points[i]
    lon2, lat2 = points[i + 1]
    return lat1 + frac * (lat2 - lat1), lon1 + frac * (lon2 - lon1)


def _edge_shape(
    points: list[tuple[float, float]], cum: list[float], at_a: float, at_b: float
) -> tuple[list[tuple[float, float]], float]:
    """(source vertices strictly between at_a and at_b, meters dropped pruning them).

    The counterpart to _point_at_fraction: where that interpolates the node
    position at a connector's `at`, this returns the real shape vertices
    that fall in the open interval between two consecutive stops, i.e. the
    road's actual bends inside one graph edge. Strict comparisons keep the
    edge's own endpoints out of the list (they are graph nodes already and
    are emitted from Graph.coords).

    Vertices within GRAPH_SHAPE_EPSILON_M of the line their neighbours
    already describe are dropped here, at build time. Every graph carries
    these shapes whether or not anyone asks for a path, and a gridded city
    spends most of its vertices restating "still straight" — the worst-case
    extraction (60 km drive radius over Manhattan, capped at
    MAX_GRAPH_SEGMENTS) keeps a graph that would otherwise be over half
    shape data. The dropped vertices are sub-lane-width detail, well under
    the accuracy of the source geometry itself — but the second return value
    says exactly how far off the retained shape is, so route() can report
    that rather than a 0.0 it hasn't earned.
    """
    total = cum[-1]
    if total <= 0.0:
        return [], 0.0
    lo, hi = at_a * total, at_b * total
    interior = [p for p, d in zip(points, cum) if lo < d < hi]
    if not interior:
        return [], 0.0
    lat_a, lon_a = _point_at_fraction(points, at_a, cum)
    lat_b, lon_b = _point_at_fraction(points, at_b, cum)
    line = [(lon_a, lat_a), *interior, (lon_b, lat_b)]
    mpd_lat = simplify.METERS_PER_DEGREE_LAT
    mpd_lon = mpd_lat * max(math.cos(math.radians(lat_a)), 1e-6)
    projected = [(lon * mpd_lon, lat * mpd_lat) for lon, lat in line]
    kept = simplify._rdp_keep_indices(projected, GRAPH_SHAPE_EPSILON_M)
    dropped_m = simplify._max_deviation_m(projected, kept)
    return [line[i] for i in kept if 0 < i < len(line) - 1], dropped_m


_ORIG_GEOM_EXPR = geo.geom_expr


def _parse_linestring_wkb(raw: bytes | bytearray | memoryview) -> list[tuple[float, float]]:
    """Parse an ISO WKB / EWKB LineString into [(lon, lat), ...] without LOAD spatial."""
    buf = memoryview(raw)
    if len(buf) < 9:
        raise ValueError("truncated WKB linestring")
    byte_order = buf[0]
    if byte_order == 1:
        endian = "<"
    elif byte_order == 0:
        endian = ">"
    else:
        raise ValueError(f"invalid WKB byte order: {byte_order}")
    gtype = struct.unpack_from(endian + "I", buf, 1)[0]
    offset = 5
    # EWKB flags: SRID (0x20000000), Z (0x80000000), M (0x40000000)
    has_srid = bool(gtype & 0x20000000)
    has_z = bool(gtype & 0x80000000)
    has_m = bool(gtype & 0x40000000)
    base_type = gtype & 0x1FFFFFFF
    if base_type >= 3000:
        has_z = has_m = True
        base_type -= 3000
    elif base_type >= 2000:
        has_m = True
        base_type -= 2000
    elif base_type >= 1000:
        has_z = True
        base_type -= 1000
    if base_type != 2:
        raise ValueError(f"expected WKB LineString (2), got {base_type}")
    if has_srid:
        offset += 4
    if len(buf) < offset + 4:
        raise ValueError("truncated WKB linestring count")
    npts = struct.unpack_from(endian + "I", buf, offset)[0]
    offset += 4
    stride = 2 + int(has_z) + int(has_m)
    needed = offset + npts * stride * 8
    if len(buf) < needed:
        raise ValueError("truncated WKB linestring coordinates")
    coords = struct.unpack_from(f"{endian}{npts * stride}d", buf, offset)
    if stride == 2:
        return [(coords[i], coords[i + 1]) for i in range(0, len(coords), 2)]
    return [(coords[i], coords[i + 1]) for i in range(0, len(coords), stride)]


def _parse_linestring_wkt(wkt: str | bytes | bytearray | memoryview) -> list[tuple[float, float]]:
    """ "LINESTRING (lon1 lat1, lon2 lat2, ...)" or raw WKB bytes -> [(lon, lat), ...]."""
    if isinstance(wkt, (bytes, bytearray, memoryview)):
        return _parse_linestring_wkb(wkt)
    inner = wkt.strip()
    inner = inner[inner.index("(") + 1 : inner.rindex(")")]
    points = []
    for pair in inner.split(","):
        lon_str, lat_str = pair.strip().split()
        points.append((float(lon_str), float(lat_str)))
    return points


def _from_source(bbox: tuple[float, float, float, float]) -> str:
    upstream = _upstream_glob()
    try:
        return cache.source_sql(THEME, upstream, bbox)
    except duckdb.Error as e:
        raise overture.UpstreamUnavailable(str(e)) from e


class Graph:
    """Weighted graph: node_id -> [(neighbor_id, weight, length_m), ...].

    length_m is the edge's true physical length regardless of weight's
    units — for constant-speed modes (walk/cycle) weight == length_m, but
    for drive weight is baked seconds (length_m / edge_speed_m_s), so
    length_m is carried separately so route() can report exact distance
    even for drive-mode (time-weighted) graphs. dijkstra() ignores it.

    Undirected by default; one-way segments (#38) add a directed edge via
    add_edge(..., directed=True), which only links a -> b. weight_is_time
    is False (the common case: constant-speed modes) when weight is plain
    length_m, meant to be divided by a mode speed_m_s at dijkstra time; it's
    True for a drive-mode graph whose per-edge weight was already baked to
    seconds at build time (variable speed per class/speed-limit) — such a
    graph must be queried with dijkstra(..., speed_m_s=1.0).

    Nodes are segment endpoints and interior connectors only, so an edge's
    two node coordinates are a chord across whatever the road actually
    does in between; the intermediate shape vertices are kept separately
    (see shape_between) so route()'s emitted geometry can follow the road.
    """

    def __init__(self):
        self.adjacency: dict[str, list[tuple[str, float, float]]] = {}
        self.coords: dict[str, tuple[float, float]] = {}  # node_id -> (lat, lon)
        self.weight_is_time: bool = False
        # True when build_graph's segment extraction hit MAX_GRAPH_SEGMENTS
        # and stopped early — this graph (and any isochrone built from it) is
        # a partial view of the actual street network in the query area.
        self.truncated: bool = False
        # Both directions of every edge, regardless of `directed` — used only
        # for connected_components()/snapping, which should treat a fragment
        # linked exclusively by one-way edges as connected either way (a
        # street being one-way for cars doesn't disconnect it as a
        # geometric/topological fragment).
        self._undirected_neighbors: dict[str, set[str]] = {}
        # True when this graph was built with want_shapes (build_graph) and
        # therefore carries edge shape vertices. False graphs are cheaper by
        # ~31% of their memory and are never handed to a path request — see
        # _get_or_build_graph's cache-lookup rule.
        self.has_shapes: bool = False
        # (from_node, to_node) -> (weight, [(lon, lat), ...], dropped_m,
        # reversed): the source segment's shape vertices strictly *between*
        # the two nodes, plus how far GRAPH_SHAPE_EPSILON_M pruning moved the
        # retained shape off the source geometry. On a has_shapes graph every
        # edge carries an entry — a straight chord's is just (weight, [], 0.0)
        # — so the parallel-edge weight comparison below sees every contender.
        # Read back through shape_between() so an emitted route line follows
        # the real road rather than cutting the chord across every curve
        # (#161 sweep).
        #
        # Keyed by the DIRECTION OF TRAVEL, exactly the identity dijkstra
        # resolves: an undirected edge registers under both (a, b) and
        # (b, a) — the second sharing the very same vertex list object, with
        # `reversed` set so shape_between hands it back in travel order —
        # while a one-way edge registers only under the direction it can
        # actually be traversed. Within a direction, parallel edges keep the
        # lowest weight, which is the one dijkstra would have taken. Keying
        # by unordered node pair instead (and falling back to (b, a) without
        # comparing weights) let a *heavier* parallel edge's geometry be
        # emitted for a traversal dijkstra made over a lighter one.
        self._edge_shapes: dict[
            tuple[str, str], tuple[float, list[tuple[float, float]], float, bool]
        ] = {}
        # (from_node, to_node) -> the source segment's Overture names.primary,
        # for every *named* edge; an unnamed segment simply has no entry.
        # Keyed and resolved exactly like _edge_shapes — by direction of
        # travel, lightest parallel edge wins (see _register_name) — because
        # a name is a property of "the segment dijkstra actually traversed",
        # same as its shape. Populated on every graph, not just a has_shapes
        # one (#448): geocode_intersection reads names off the cheap
        # shapeless walk graph, and a dict of short strings costs nothing
        # like the vertex lists want_shapes=True retains.
        self._edge_names: dict[tuple[str, str], str] = {}

    def __getstate__(self):
        # The native search handle (_native_csr) is a Rust object and must
        # never reach the on-disk graph pickle; it is rebuilt on demand.
        state = self.__dict__.copy()
        state.pop("_native_csr", None)
        return state

    def add_node(self, node_id: str, lat: float, lon: float) -> None:
        self.__dict__.pop("_native_csr", None)
        self.adjacency.setdefault(node_id, [])
        self._undirected_neighbors.setdefault(node_id, set())
        self.coords.setdefault(node_id, (lat, lon))

    def add_edge(
        self,
        a: str,
        b: str,
        weight: float,
        length_m: float,
        directed: bool = False,
        shape: list[tuple[float, float]] | None = None,
        shape_dropped_m: float = 0.0,
        name: str | None = None,
    ) -> None:
        self.__dict__.pop("_native_csr", None)
        if a == b:
            return
        # Names go first, before this edge joins adjacency: _register_name's
        # parallel-edge comparison is against the edges already traversable
        # in that direction, and this one must not be its own competitor.
        self._register_name(a, b, weight, name)
        if not directed:
            self._register_name(b, a, weight, name)
        self.adjacency[a].append((b, weight, length_m))
        self._undirected_neighbors[a].add(b)
        self._undirected_neighbors[b].add(a)
        if not directed:
            self.adjacency[b].append((a, weight, length_m))
        # On a shape-carrying graph EVERY edge registers, straight chords
        # included (empty vertices, 0.0 dropped): _register_shape's min-weight
        # rule for parallel edges only resolves the way dijkstra does if it
        # sees every contender, and skipping straight edges let a heavier
        # curvy edge keep the slot against a lighter straight one it could
        # never have beaten. It also keeps an all-pruned edge's dropped_m —
        # losing that would put the emitted line right back on the chord
        # while reporting a deviation of 0.0.
        if self.has_shapes or shape or shape_dropped_m:
            vertices = shape or []
            self._register_shape(a, b, weight, vertices, shape_dropped_m, False)
            if not directed:
                # Same list object, flagged for reversal on read: the mirror
                # entry costs a dict slot, not a second copy of the geometry.
                self._register_shape(b, a, weight, vertices, shape_dropped_m, True)

    def _register_name(self, frm: str, to: str, weight: float, name: str | None) -> None:
        """Record `name` as the name of the frm -> to edge dijkstra would take.

        The same parallel-edge rule as _register_shape: among the edges
        traversable frm -> to, the lightest one owns the slot, and the first
        registered keeps it on a tie. Must run before the edge joins
        adjacency (see add_edge) so the comparison sees only its
        predecessors. An unnamed edge that wins clears the slot rather than
        leaving a heavier named road's name behind — name_between answering
        "Main St" for a traversal dijkstra made over an unnamed path would
        put a road name on a segment the route never used (#441's map_match
        stitching is exactly that reader).
        """
        if to in self._undirected_neighbors[frm]:
            # A parallel edge exists in *some* direction; only the ones
            # traversable frm -> to compete, and adjacency lists are
            # degree-sized, so scanning one is cheaper than a second dict.
            prior = [w for t, w, _ in self.adjacency[frm] if t == to]
            if prior and weight >= min(prior):
                return
        if name is None:
            self._edge_names.pop((frm, to), None)
        else:
            self._edge_names[(frm, to)] = name

    def _register_shape(
        self,
        frm: str,
        to: str,
        weight: float,
        vertices: list[tuple[float, float]],
        dropped_m: float,
        is_reversed: bool,
    ) -> None:
        existing = self._edge_shapes.get((frm, to))
        if existing is None or weight < existing[0]:
            self._edge_shapes[(frm, to)] = (weight, vertices, dropped_m, is_reversed)

    def shape_between(self, a: str, b: str) -> tuple[list[tuple[float, float]], float]:
        """(shape vertices strictly between `a` and `b` in a -> b order, meters dropped).

        Empty and 0.0 when the edge is a straight chord (or unknown, or this
        graph carries no shapes at all).

        Resolves the same way dijkstra does: among the edges traversable from
        `a` to `b`, the lowest-weight one. That matters whenever parallel
        edges connect the same pair — an undirected 50-weight edge bulging
        north plus a one-way 100-weight edge bulging south, say. Serving the
        stored (b, a) entry without comparing weights returned the south
        bulge for a traversal dijkstra made over the north one, so the
        emitted line was a road the route never used.
        """
        entry = self._edge_shapes.get((a, b))
        if entry is None:
            return [], 0.0
        _, vertices, dropped_m, is_reversed = entry
        return (list(reversed(vertices)) if is_reversed else vertices), dropped_m

    def name_between(self, a: str, b: str) -> str | None:
        """Overture names.primary of the edge dijkstra would traverse from
        `a` to `b`, or None when that segment carried no name (or no edge
        runs a -> b). Direction-agnostic: a road's name doesn't flip with
        travel direction, so this is just shape_between's parallel-edge
        resolution rule (same (a, b) key, see _register_name) minus the
        reversal shape_between needs for its vertex order. Answered on
        every graph, shapeless ones included (#448).
        """
        return self._edge_names.get((a, b))

    def node_count(self) -> int:
        return len(self.adjacency)

    def edge_count(self) -> int:
        """Undirected edge count: each undirected edge counts once, each
        directed (one-way) edge also counts once (it's stored only once
        internally, unlike an undirected edge's two adjacency entries). An
        undirected edge appears as both (a,b) and (b,a) adjacency entries, a
        directed one only as (a,b) — count entries per unordered pair to
        tell them apart cheaply."""
        counts: dict[tuple[str, str], int] = {}
        for a, neighbors in self.adjacency.items():
            for b, _weight, _length in neighbors:
                key = (min(a, b), max(a, b))
                counts[key] = counts.get(key, 0) + 1
        return sum(1 if c == 1 else c // 2 for c in counts.values())

    def nearest_node(self, lat: float, lon: float) -> str | None:
        best_id, best_d = None, math.inf
        for node_id, (nlat, nlon) in self.coords.items():
            d = _haversine_m(lat, lon, nlat, nlon)
            if d < best_d:
                best_id, best_d = node_id, d
        return best_id

    def _topology_fingerprint(self) -> tuple[int, int]:
        """Cheap stand-in for "has the graph been mutated since": node count
        plus undirected adjacency entries. add_node/add_edge only ever grow
        both (nothing removes a node or an edge), so any mutation changes
        it. Summing set sizes is a single O(N) dict pass with no allocation
        — far cheaper than the BFS it guards."""
        return (
            len(self.adjacency),
            sum(len(n) for n in self._undirected_neighbors.values()),
        )

    def connected_components(self) -> list[set[str]]:
        """Node ids grouped by connectivity (weak/undirected BFS — see
        _undirected_neighbors).

        Memoized on the instance: build_graph is append-only and nothing
        mutates a Graph after it is handed out, yet snap_to_graph needs the
        labelling twice per route and once per point in travel_time_matrix.
        The cache is keyed on _topology_fingerprint so a graph that *is*
        grown afterwards (tests assembling one by hand) recomputes rather
        than answering for the old shape. Stored under a private attribute
        read through getattr: a graph unpickled from a pre-cache persist
        has no slot for it and must behave exactly like a fresh one.
        """
        fingerprint = self._topology_fingerprint()
        cached = getattr(self, "_components_cache", None)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        components = self._compute_connected_components()
        self._components_cache = (fingerprint, components)
        return components

    def _compute_connected_components(self) -> list[set[str]]:
        """The uncached BFS behind connected_components()."""
        seen: set[str] = set()
        components: list[set[str]] = []
        for start in self.adjacency:
            if start in seen:
                continue
            component: set[str] = set()
            stack = [start]
            seen.add(start)
            while stack:
                node = stack.pop()
                component.add(node)
                for neighbor in self._undirected_neighbors.get(node, ()):
                    if neighbor not in seen:
                        seen.add(neighbor)
                        stack.append(neighbor)
            components.append(component)
        return components


def _convert_speed_to_m_s(value: float, unit: str | None) -> float:
    """Overture speed_limits values default to km/h when unit is absent/unrecognized."""
    unit = (unit or "km/h").strip().lower()
    if unit in ("mph", "mi/h"):
        return value * 0.44704
    return value / 3.6  # km/h, kph, kmh, or unrecognized — assume km/h


def _covers_whole_segment(between) -> bool:
    """True when a rule's `between` linear-reference range is the whole segment.

    Overture scopes a speed_limits/access_restrictions entry to a sub-range
    of the segment via `between: [start, end]` in [0, 1]; an absent/empty
    range and the full [0.0, 1.0] range both mean "the whole segment". A
    malformed range (not two numbers) is treated as a sub-range, i.e. the
    rule is NOT applied to the whole segment.
    """
    if not between:
        return True
    try:
        start, end = between
        return float(start) <= 0.0 and float(end) >= 1.0
    except (TypeError, ValueError):
        return False


def _speed_limit_m_s(speed_limits: list | None) -> float | None:
    """Slowest whole-segment max_speed in speed_limits, in m/s, or None.

    Entries whose `between` linear-reference range doesn't cover the whole
    segment ([0.0, 1.0] or unset — see _covers_whole_segment) are skipped —
    re-deriving a sub-range limit against each post-split edge's own
    [at_a, at_b] window is a documented follow-up, not attempted here. When
    several whole-segment entries apply (e.g. different `when` conditions),
    the slowest one is used, matching the conservative spirit of the
    class-based fallback.
    """
    if not speed_limits:
        return None
    best = None
    for entry in speed_limits:
        if not _covers_whole_segment(entry.get("between")):
            continue
        max_speed = entry.get("max_speed")
        if not max_speed:
            continue
        value = max_speed.get("value")
        if value is None:
            continue
        m_s = _convert_speed_to_m_s(value, max_speed.get("unit"))
        if m_s > 0 and (best is None or m_s < best):
            best = m_s
    return best


def _drive_edge_speed_m_s(cls: str | None, speed_limits: list | None) -> float:
    """Per-edge driving speed: posted speed_limits if present, else a class default."""
    limit = _speed_limit_m_s(speed_limits)
    if limit is not None:
        return limit
    return DRIVE_CLASS_SPEEDS_M_S.get(cls, DRIVE_DEFAULT_CLASS_SPEED_M_S)


def _restriction_applies_to_mode(entry: dict, mode: str) -> bool:
    """Does an access_restrictions entry's `when.mode` list name `mode`?

    An entry with no mode list applies to every (non-walk) mode; otherwise it
    applies when the list intersects RESTRICTION_MODE_TOKENS[mode] — so a
    truck/hgv/motorcycle-only rule never touches car routing and a
    motor_vehicle rule never touches a bicycle (see the token table).
    """
    when = entry.get("when") or {}
    modes = when.get("mode") or []
    if not modes:
        return True
    return bool(set(modes) & RESTRICTION_MODE_TOKENS.get(mode, set()))


def _restriction_is_conditional(entry: dict) -> bool:
    """True when the rule only holds under a condition the router can't
    evaluate (RESTRICTION_CONDITIONAL_WHEN_KEYS, e.g. a time window)."""
    when = entry.get("when") or {}
    return any(when.get(key) for key in RESTRICTION_CONDITIONAL_WHEN_KEYS)


def _restriction_headings(entry: dict) -> tuple[bool, bool]:
    """(touches_forward, touches_backward) for an entry's `when.heading`;
    no heading (or an unknown one) touches both directions."""
    heading = (entry.get("when") or {}).get("heading")
    if heading == "forward":
        return True, False
    if heading == "backward":
        return False, True
    return True, True


def _oneway_allowed(access_restrictions: list | None, mode: str) -> tuple[bool, bool]:
    """(forward_allowed, backward_allowed) for `mode` along a segment's digitized order.

    Walk mode always ignores restrictions — pedestrians aren't bound by
    vehicle one-way rules — and returns (True, True) unconditionally. For
    cycle/drive the entries are reduced as follows (deliberately minimal;
    anything not listed here is ignored):

    * Mode scoping: an entry whose `when.mode` list is present but doesn't
      intersect this mode's RESTRICTION_MODE_TOKENS is ignored — a
      bicycle-only restriction shouldn't stop a car, a truck ban shouldn't
      stop a car, and vice versa (see _restriction_applies_to_mode).
    * Sub-range rules: an entry whose `between` range doesn't cover the
      whole segment (see _covers_whole_segment) is ignored. It says nothing
      about the rest of the segment, and the graph builder has no way to
      apply it to only part of one; applying it to the whole segment (the
      old behaviour) dropped or directed roads that are mostly open.
    * Conditional rules: an entry whose `when` carries a condition the
      router can't evaluate (`during` time windows, `using` purposes,
      `recognized`/`vehicle` qualifiers — RESTRICTION_CONDITIONAL_WHEN_KEYS)
      is ignored when the segment also carries an unconditional applicable
      rule — the unconditional rule is the all-hours truth and the
      conditional one only refines it. When no unconditional rule exists
      the conditional ones are applied as if the condition held: a "no
      entry 07:00-19:00" street is treated as no-entry, which keeps the
      router from suggesting an illegal turn.
    * access_type "denied" with a `when.heading` of "forward"/"backward"
      closes that direction (leaving the graph edge directed the other
      way); with no heading it closes both (the segment is skipped).
    * access_type "allowed"/"designated" is an exception that reopens the
      direction(s) it names, overriding any "denied" for this mode no
      matter the entry order — the contraflow bicycle lane pattern:
      `denied` (all vehicles, backward) + `allowed` (bicycle, backward)
      leaves cycle two-way and drive one-way. Other access_type values
      (e.g. "private") are not interpreted.
    """
    if mode == "walk" or not access_restrictions:
        return True, True
    applicable = [
        entry
        for entry in access_restrictions
        if isinstance(entry, dict)
        and entry.get("access_type") in ("denied", "allowed", "designated")
        and _restriction_applies_to_mode(entry, mode)
        and _covers_whole_segment(entry.get("between"))
    ]
    if any(not _restriction_is_conditional(entry) for entry in applicable):
        applicable = [entry for entry in applicable if not _restriction_is_conditional(entry)]

    forward_allowed, backward_allowed = True, True
    for entry in applicable:
        if entry.get("access_type") != "denied":
            continue
        hits_forward, hits_backward = _restriction_headings(entry)
        forward_allowed = forward_allowed and not hits_forward
        backward_allowed = backward_allowed and not hits_backward
    for entry in applicable:
        if entry.get("access_type") not in ("allowed", "designated"):
            continue
        hits_forward, hits_backward = _restriction_headings(entry)
        forward_allowed = forward_allowed or hits_forward
        backward_allowed = backward_allowed or hits_backward
    return forward_allowed, backward_allowed


def _add_segments_native(
    graph: Graph,
    rows: list,
    mode: str,
    excluded_classes: set[str],
    respects_oneway: bool,
    bake_time: bool,
) -> None:
    """build_graph's segment loop, run by placeroot_native (shapeless graphs only).

    Python keeps the per-row decisions that read the mode config (class
    exclusion, one-way access, drive speed, primary name). The extension does
    the WKT parse, haversine, connector interpolation and node/edge emission,
    returning the add_node / add_edge calls in the order the Python loop makes
    them. Replaying those calls leaves the Graph identical to the pure-Python
    build: add_edge only needs its endpoints to exist, so emitting every node
    before the edges gives the same adjacency, name and coordinate state.

    One difference, limited to malformed input: _oneway_allowed and
    _drive_edge_speed_m_s run before the WKT parse here, so a row whose WKT is
    unparseable *and* whose access_restrictions are malformed enough to raise
    would raise here, where the Python loop skipped it. Overture data does not
    produce such rows.
    """
    prepared: list[tuple] = []
    names: list[str | None] = []
    for _id, cls, connectors, speed_limits, access_restrictions, segment_names, wkt in rows:
        if cls is not None and cls in excluded_classes:
            continue
        if wkt is None:
            continue
        forward_allowed, backward_allowed = (
            _oneway_allowed(access_restrictions, mode) if respects_oneway else (True, True)
        )
        # 1.0 for untimed graphs: length / 1.0 is bit-identical to the plain length.
        speed = _drive_edge_speed_m_s(cls, speed_limits) if bake_time else 1.0
        prepared.append((wkt, connectors, forward_allowed, backward_allowed, speed))
        names.append(segment_names.get("primary") if segment_names else None)

    (
        node_ids,
        lats,
        lons,
        edge_a,
        edge_b,
        weights,
        lengths,
        directed,
        row_ids,
    ) = native.build_graph_arrays(prepared, EARTH_RADIUS_M)
    for node_id, lat, lon in zip(node_ids, lats, lons):
        graph.add_node(node_id, lat, lon)
    for a, b, weight, length_m, is_directed, row in zip(
        edge_a, edge_b, weights, lengths, directed, row_ids
    ):
        graph.add_edge(
            node_ids[a],
            node_ids[b],
            weight,
            length_m,
            directed=is_directed,
            name=names[row] if row >= 0 else None,
        )


def build_graph(
    lat: float,
    lon: float,
    radius_m: float,
    mode: str = "walk",
    speed_m_s: float | None = None,
    want_shapes: bool = False,
    radius_cap_m: float | None = None,
    avoid: Iterable[str] = (),
) -> Graph:
    """Street graph for `mode` within radius_m of (lat, lon).

    want_shapes decides whether the per-edge shape vertices route(
    include_path=True) needs are computed and retained (Graph.shape_between).
    They cost ~31% of the graph's memory plus an RDP pass per edge, and
    isochrone — the heaviest user of the graph cache — never reads them, so
    they are off by default and requested explicitly. The resulting Graph
    carries has_shapes so the cache can refuse to serve a shapeless graph to
    a path request; see _get_or_build_graph.

    radius_cap_m overrides the mode's MODE_CONFIG max_radius_m as the largest
    radius this extraction may use; optimize_route passes the wider
    STOPS_MAX_EXTRACTION_RADIUS_M for n >= 3 stops (see that constant).

    avoid (#425) overlays extra road classes onto the mode's own exclusion
    set — see AVOIDABLE_CLASSES and _excluded_classes_for. Only "motorway"
    and "trunk" are accepted (each also removing its _link ramps); an avoid
    class the mode already excludes (walk/cycle exclude both) changes
    nothing, and the resulting graph is the mode's plain graph. Callers pass
    an already-validated tuple from normalize_avoid; the caching layer keys
    on the *effective* exclusion difference, so a no-op avoid shares the
    plain graph's cache slot rather than rebuilding an identical graph.

    Raises RadiusTooLarge if radius_m exceeds that cap,
    SchemaDegraded if the transportation dataset is missing geometry/bbox,
    UnsupportedMode for an unknown mode string, or UpstreamUnavailable if
    the remote scan fails.

    speed_m_s, when given, overrides the mode's speed model with a single
    constant speed for every edge (bypassing speed_limits/class defaults
    for drive) — every mode's graph then stores plain length_m weights
    (Graph.weight_is_time stays False) and the caller divides by speed_m_s
    at dijkstra time, same as the original walk-only design. Only a
    speed_m_s-less "drive" call bakes per-edge time weights.

    Defense in depth against a dense-urban extraction pulling an unbounded
    graph within an otherwise-valid radius: the segment extraction query
    carries a LIMIT of MAX_GRAPH_SEGMENTS + 1 rows. When that limit is hit,
    only the first MAX_GRAPH_SEGMENTS rows are used to build the graph and
    the returned Graph's `truncated` flag is set True — a partial-but-honest
    graph rather than an unbounded one, or a silent undercount.
    """
    progress.report(
        "Building the street graph for this area from Overture's road "
        "network — the first walk here is slow even when tiles are warm "
        "(tiles are not a built graph); the graph is then cached in "
        "memory and on disk",
        eta_s=progress.GRAPH_BUILD_S,
    )
    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    config = MODE_CONFIG[mode]
    max_radius_m = radius_cap_m if radius_cap_m is not None else config["max_radius_m"]
    if radius_m > max_radius_m:
        raise RadiusTooLarge(radius_m, max_radius_m)

    bake_time = mode == "drive" and speed_m_s is None
    excluded_classes = _excluded_classes_for(mode, avoid)
    if not want_shapes:
        from placeroot import pmtiles

        pm_graph = pmtiles.build_graph(
            lat,
            lon,
            radius_m,
            sorted(excluded_classes),
            mode,
            config["respects_oneway"],
            bake_time,
            max_tiles=400,
            max_segments=MAX_GRAPH_SEGMENTS,
        )
        if pm_graph is not None:
            (
                node_ids,
                lats,
                lons,
                edge_a,
                edge_b,
                weights,
                lengths,
                directed,
                edge_names,
                pm_truncated,
            ) = pm_graph
            graph = Graph()
            graph.has_shapes = False
            graph.weight_is_time = bake_time
            graph.truncated = bool(pm_truncated)
            adj = {nid: [] for nid in node_ids}
            undir = {nid: set() for nid in node_ids}
            coords = dict(zip(node_ids, zip(lats, lons)))
            en = graph._edge_names
            for a, b, weight, length_m, is_directed, ename in zip(
                edge_a, edge_b, weights, lengths, directed, edge_names
            ):
                na = node_ids[a]
                nb = node_ids[b]
                adj[na].append((nb, weight, length_m))
                undir[na].add(nb)
                undir[nb].add(na)
                if not is_directed:
                    adj[nb].append((na, weight, length_m))
                if ename is not None:
                    en.setdefault((na, nb), ename)
                    if not is_directed:
                        en.setdefault((nb, na), ename)
            graph.adjacency = adj
            graph._undirected_neighbors = undir
            graph.coords = coords
            return graph

    upstream = _upstream_glob()
    missing = set(_check_schema(upstream))
    xmin, ymin, xmax, ymax = geo.bbox_around(lat, lon, radius_m)
    bbox = (xmin, ymin, xmax, ymax)
    bbox_filter, bbox_params = geo.bbox_filter_sql(xmin, ymin, xmax, ymax)

    present = db.probe_schema(upstream)
    class_expr = "NULL" if "class" in missing else "class"
    connectors_expr = "NULL" if "connectors" in missing else "connectors"
    speed_limits_missing = present is not None and "speed_limits" not in present
    speed_limits_expr = "NULL" if speed_limits_missing else "speed_limits"
    access_missing = present is not None and "access_restrictions" not in present
    access_expr = "NULL" if access_missing else "access_restrictions"
    # names (#441): only read for map_match's road-name aggregation — route()
    # itself has never surfaced this and still doesn't; the column just rides
    # along with the same "optional/possibly-absent" treatment as
    # speed_limits/access_restrictions above rather than being ESSENTIAL_COLUMNS.
    names_missing = present is not None and "names" not in present
    names_expr = "NULL" if names_missing else "names"
    # DuckDB reads both Overture GeoParquet (GEOMETRY) and local WKB BLOB
    # fixtures as raw WKB bytes without loading the spatial extension (~440 ms
    # cold) or formatting WKT text; _parse_linestring_wkt and placeroot_native
    # decode both WKB bytes and WKT strings directly. Honor monkeypatched
    # geo.geom_expr (unit tests that inject a custom SQL expression).
    wkt_expr = (
        "geometry" if geo.geom_expr is _ORIG_GEOM_EXPR else geo.geom_expr(upstream, as_wkt=True)
    )
    # Overture's transportation theme also carries rail (and other non-road)
    # segments under the same table; subtype isn't in our fixture (road-only
    # by construction) so this only filters when the column is actually
    # present, i.e. against real Overture data.
    subtype_filter = (
        "AND (subtype = 'road' OR subtype IS NULL)"
        if present is not None and "subtype" in present
        else ""
    )
    # The mode's class exclusions (plus any avoid overlay) are applied in
    # SQL, not after the fetch, so the LIMIT below counts only rows the
    # graph can actually use: a dense box full of footways used to spend a
    # drive graph's whole row budget on segments Python then threw away.
    # The Python-side check further down stays as a cheap second line of
    # defense (and is the only one when the class column is absent).
    params = dict(bbox_params)
    excluded_classes = _excluded_classes_for(mode, avoid)
    class_filter = ""
    if class_expr != "NULL" and excluded_classes:
        placeholders = []
        for i, excluded in enumerate(sorted(excluded_classes)):
            params[f"excluded_class_{i}"] = excluded
            placeholders.append(f"$excluded_class_{i}")
        class_filter = f"AND (class IS NULL OR class NOT IN ({', '.join(placeholders)}))"
    # LIMIT to one past the cap: fetching exactly MAX_GRAPH_SEGMENTS would
    # look identical whether the true result set was exactly that size or
    # much larger, so the extra row is how truncation is detected below
    # without a separate COUNT(*) query. ORDER BY makes the cap meaningful:
    # without one DuckDB hands back whichever rows it scanned first, so a
    # truncated graph was an arbitrary slice of the box. Ordering by the
    # squared equirectangular distance of each segment's bbox centre from
    # the query centre (longitude scaled by cos(lat), no spatial function
    # needed) keeps the rows nearest the query — the ones a route or
    # isochrone from (lat, lon) reaches first — and the id tie-break makes
    # the slice deterministic across runs. For an antimeridian-crossing box
    # the naive longitude difference misorders the far side of the seam;
    # that only affects which rows a *truncated* graph keeps.
    params["center_lon"] = lon
    params["center_lat"] = lat
    params["lon_scale"] = max(math.cos(math.radians(lat)), 1e-6)
    sql = f"""
        SELECT
            id,
            {class_expr} AS class,
            {connectors_expr} AS connectors,
            {speed_limits_expr} AS speed_limits,
            {access_expr} AS access_restrictions,
            {names_expr} AS names,
            {wkt_expr} AS wkt
        FROM {_from_source(bbox)}
        WHERE {bbox_filter}
          {subtype_filter}
          {class_filter}
        ORDER BY
            (((bbox.xmin + bbox.xmax) / 2 - $center_lon) * $lon_scale)
              * (((bbox.xmin + bbox.xmax) / 2 - $center_lon) * $lon_scale)
            + ((bbox.ymin + bbox.ymax) / 2 - $center_lat)
              * ((bbox.ymin + bbox.ymax) / 2 - $center_lat),
            id
        LIMIT {MAX_GRAPH_SEGMENTS + 1}
    """
    try:
        # Only load the spatial extension when the geometry expression actually
        # calls an ST_* function (e.g. a monkeypatched WKT expression in tests).
        if "ST_" in wkt_expr:
            db.ensure_spatial()
        with db.read_conn() as rc:
            rows = rc.execute(sql, params).fetchall()
    except duckdb.Error as e:
        raise UpstreamUnavailable(str(e)) from e

    truncated = len(rows) > MAX_GRAPH_SEGMENTS
    if truncated:
        rows = rows[:MAX_GRAPH_SEGMENTS]
        logger.warning(
            "build_graph: segment extraction hit MAX_GRAPH_SEGMENTS=%d within "
            "%.0fm of (%s, %s); graph is truncated",
            MAX_GRAPH_SEGMENTS,
            radius_m,
            lat,
            lon,
        )

    graph = Graph()
    graph.has_shapes = want_shapes
    graph.weight_is_time = bake_time
    graph.truncated = truncated
    respects_oneway = config["respects_oneway"]
    if native.AVAILABLE and not want_shapes:
        _add_segments_native(graph, rows, mode, excluded_classes, respects_oneway, bake_time)
        return graph
    for _id, cls, connectors, speed_limits, access_restrictions, names, wkt in rows:
        if cls is not None and cls in excluded_classes:
            continue
        # A segment with no geometry (NULL in the source, or a WKT
        # expression that produced nothing) has no place in the graph;
        # _parse_linestring_wkt would raise AttributeError on None, which
        # the malformed-WKT guard below never caught.
        if wkt is None:
            continue
        primary_name = names.get("primary") if names else None
        try:
            points = _parse_linestring_wkt(wkt)
        except (ValueError, IndexError):
            continue
        if len(points) < 2:
            continue

        start_lon, start_lat = points[0]
        end_lon, end_lat = points[-1]
        # Overture may attach more than one connector to the same endpoint
        # (at=0 or at=1) — e.g. two junction connectors sharing a position.
        # Every one of them must become a graph node, or a neighbouring
        # segment that references only the "other" connector is left
        # dangling; the first becomes the endpoint's node and the rest are
        # tied to it with zero-length edges below.
        start_ids: list[str] = []
        end_ids: list[str] = []
        interior: list[tuple[float, str]] = []  # (at, connector_id), 0 < at < 1
        if connectors:
            for conn in connectors:
                at = conn["at"]
                if at <= 0.0:
                    start_ids.append(conn["connector_id"])
                elif at >= 1.0:
                    end_ids.append(conn["connector_id"])
                else:
                    interior.append((at, conn["connector_id"]))
        if not start_ids:
            start_ids.append(f"pt_{round(start_lon, 6)}_{round(start_lat, 6)}")
        if not end_ids:
            end_ids.append(f"pt_{round(end_lon, 6)}_{round(end_lat, 6)}")
        start_id, end_id = start_ids[0], end_ids[0]

        cum = _cumulative_lengths_m(points)
        total_length_m = cum[-1]

        # Node stops along the segment's arc-length parameterization, sorted
        # by `at`: the two endpoints plus any interior connectors (mid-segment
        # intersections). Each consecutive pair becomes one graph edge, so a
        # segment shared with another segment only via an interior connector
        # still gets linked into the graph at that connector's node.
        stops = [(0.0, start_id)] + sorted(interior) + [(1.0, end_id)]

        graph.add_node(start_id, start_lat, start_lon)
        graph.add_node(end_id, end_lat, end_lon)
        for at, connector_id in interior:
            ilat, ilon = _point_at_fraction(points, at, cum)
            graph.add_node(connector_id, ilat, ilon)
        # Co-located duplicate endpoint connectors: a connector is a point,
        # not a direction, so the tie is undirected and free regardless of
        # the segment's own one-way status.
        for anchor_id, (alat, alon), duplicates in (
            (start_id, (start_lat, start_lon), start_ids[1:]),
            (end_id, (end_lat, end_lon), end_ids[1:]),
        ):
            for duplicate_id in duplicates:
                graph.add_node(duplicate_id, alat, alon)
                graph.add_edge(anchor_id, duplicate_id, 0.0, 0.0, directed=False)

        forward_allowed, backward_allowed = (
            _oneway_allowed(access_restrictions, mode) if respects_oneway else (True, True)
        )
        if not forward_allowed and not backward_allowed:
            continue

        edge_speed_m_s = _drive_edge_speed_m_s(cls, speed_limits) if bake_time else None
        for (at_a, id_a), (at_b, id_b) in zip(stops, stops[1:]):
            edge_length_m = (at_b - at_a) * total_length_m
            weight = edge_length_m / edge_speed_m_s if bake_time else edge_length_m
            # edge_length_m is measured along the source geometry, so the
            # edge's real shape has to travel with it — otherwise the only
            # thing left of this segment's curves is a chord between two
            # nodes that is shorter than the length the router charges for
            # it (#161 sweep: a Conzelman Rd switchback came back as a
            # 2-point line 851 m short of its own distance_m).
            shape, dropped_m = _edge_shape(points, cum, at_a, at_b) if want_shapes else ([], 0.0)
            if forward_allowed and backward_allowed:
                graph.add_edge(
                    id_a,
                    id_b,
                    weight,
                    edge_length_m,
                    directed=False,
                    shape=shape,
                    shape_dropped_m=dropped_m,
                    name=primary_name,
                )
            elif forward_allowed:
                graph.add_edge(
                    id_a,
                    id_b,
                    weight,
                    edge_length_m,
                    directed=True,
                    shape=shape,
                    shape_dropped_m=dropped_m,
                    name=primary_name,
                )
            else:
                graph.add_edge(
                    id_b,
                    id_a,
                    weight,
                    edge_length_m,
                    directed=True,
                    shape=list(reversed(shape)),
                    shape_dropped_m=dropped_m,
                    name=primary_name,
                )

    return graph


def dijkstra(graph: Graph, source: str, max_seconds: float, speed_m_s: float) -> dict[str, float]:
    """node_id -> elapsed seconds, for every node reachable within max_seconds."""
    dist: dict[str, float] = {source: 0.0}
    heap = [(0.0, source)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        if d > max_seconds:
            continue
        for neighbor, weight, _length_m in graph.adjacency[node]:
            nd = d + weight / speed_m_s
            if nd <= max_seconds and nd < dist.get(neighbor, math.inf):
                dist[neighbor] = nd
                heapq.heappush(heap, (nd, neighbor))
    return dist


def snap_to_graph(
    graph: Graph,
    lat: float,
    lon: float,
    snap_radius_m: float = SNAP_RADIUS_M,
    min_component_nodes: int = MIN_USABLE_COMPONENT_NODES,
) -> str | None:
    """Nearest usable-component node to (lat, lon), or None if none qualifies.

    "Usable" means: within snap_radius_m, and belonging to a connected
    component with at least min_component_nodes nodes (or the graph's
    largest component, if every component happens to be smaller than the
    threshold). This avoids snapping the origin onto a tiny disconnected
    fragment — e.g. an isolated sidewalk pair — that happens to sit closer
    to the query point than the real street network.

    When nothing usable lies within snap_radius_m, the search widens once,
    to SNAP_FALLBACK_FACTOR x snap_radius_m, for a usable-component node
    only. A point that is a POI centroid inside a large campus — an
    airport terminal, a park, a mall — routinely sits a few hundred meters
    from the real road network with only service-road slivers nearby
    (measured at Austin-Bergstrom: nearest main-network node 455m out,
    everything closer a 1-4 node fragment), and "drive to the airport"
    should snap to the entrance road rather than fail with
    no_graph_nearby. Tiny fragments never qualify at fallback range; a
    genuinely off-network point (4x the radius from any real road) still
    returns None.
    """
    components = graph.connected_components()
    if not components:
        return None
    largest = max(components, key=len)
    component_of: dict[str, set[str]] = {}
    for component in components:
        for node_id in component:
            component_of[node_id] = component

    fallback_radius_m = snap_radius_m * SNAP_FALLBACK_FACTOR
    candidates = []
    for node_id, (nlat, nlon) in graph.coords.items():
        d = _haversine_m(lat, lon, nlat, nlon)
        if d <= fallback_radius_m:
            candidates.append((d, node_id))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])

    in_radius = [pair for pair in candidates if pair[0] <= snap_radius_m]
    if in_radius:
        nearest_d, nearest_id = in_radius[0]
        nearest_component = component_of[nearest_id]
        if len(nearest_component) >= min_component_nodes or nearest_component is largest:
            return nearest_id

        # The nearest node is stuck in a small disconnected fragment; look
        # further out (still within the snap radius) for a node in a usable
        # component instead.
        for d, node_id in in_radius[1:]:
            component = component_of[node_id]
            if len(component) >= min_component_nodes or component is largest:
                logger.info(
                    "snap_to_graph: nearest node %s is %.1fm away in an isolated "
                    "%d-node fragment; snapping to %s (%.1fm away, %d-node "
                    "component) instead",
                    nearest_id,
                    nearest_d,
                    len(nearest_component),
                    node_id,
                    d,
                    len(component),
                )
                return node_id

    # Nothing usable within the snap radius (empty, or tiny fragments only):
    # one widened pass for a usable-component node — see the docstring.
    # Unlike the in-radius pass, "is the graph's largest component" is NOT
    # good enough out here: a graph whose largest component is itself a
    # tiny sliver must stay None so route()'s larger retry radius (and
    # ultimately NoGraphNearby) runs, rather than snapping two far-away
    # points onto the sliver and returning a garbage route.
    for d, node_id in candidates:
        if d <= snap_radius_m:
            continue
        component = component_of[node_id]
        if len(component) >= min_component_nodes:
            logger.info(
                "snap_to_graph: nothing usable within %.0fm of (%.5f, %.5f); "
                "snapping to %s %.1fm out (%d-node component)",
                snap_radius_m,
                lat,
                lon,
                node_id,
                d,
                len(component),
            )
            return node_id

    # Everything within fallback range is a tiny fragment.
    return None


def convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Convex hull of (x, y) points via the monotone chain algorithm.

    Returns hull vertices in counter-clockwise order, not closed (first
    point isn't repeated at the end). No external geometry dependency.
    """
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _polygon_area_m2(
    hull_lonlat: list[tuple[float, float]], origin_lat: float, origin_lon: float
) -> float:
    """Planar (equirectangular, origin-centered) shoelace area — fine at this scale."""
    if len(hull_lonlat) < 3:
        return 0.0
    m_per_deg_lat = 110_540.0
    m_per_deg_lon = 111_320.0 * max(math.cos(math.radians(origin_lat)), 1e-6)
    xy = [
        ((lon - origin_lon) * m_per_deg_lon, (lat - origin_lat) * m_per_deg_lat)
        for lon, lat in hull_lonlat
    ]
    area2 = 0.0
    n = len(xy)
    for i in range(n):
        x1, y1 = xy[i]
        x2, y2 = xy[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    return abs(area2) / 2.0


def decimate(points: list[tuple[float, float]], max_points: int) -> list[tuple[float, float]]:
    """Evenly-spaced decimation of a point sequence down to max_points."""
    if max_points < 3 or len(points) <= max_points:
        return points
    step = len(points) / max_points
    indices = sorted({int(i * step) for i in range(max_points)})
    return [points[i] for i in indices]


def _ring_to_geojson(ring_lonlat: list[tuple[float, float]]) -> dict:
    """Close (if needed) and wrap an (lon, lat) ring as a GeoJSON Polygon."""
    if not ring_lonlat:
        return {"type": "Polygon", "coordinates": []}
    ring = [[lon, lat] for lon, lat in ring_lonlat]
    if ring[0] != ring[-1]:
        ring.append(ring[0])  # GeoJSON polygons are closed rings
    return {"type": "Polygon", "coordinates": [ring]}


def point_in_ring(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test against a closed (lon, lat) ring."""
    inside = False
    n = len(ring)
    for i in range(n - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        if (y1 > lat) != (y2 > lat):
            x_at_lat = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
            if lon < x_at_lat:
                inside = not inside
    return inside


def _convex_polygon(
    lonlat_points: list[tuple[float, float]],
) -> tuple[list[tuple[float, float]], bool]:
    """Convex hull of lonlat_points, decimated to fit the point/token budgets.

    Returns (ring, truncated); ring is open (first != last).
    """
    hull = convex_hull(lonlat_points)
    ring = decimate(hull, MAX_POLYGON_POINTS)
    budget_tokens = budget.token_budget()
    truncated = len(ring) < len(hull)
    cap = len(ring)
    while cap > 4 and budget.estimate_tokens(_ring_to_geojson(ring)) > budget_tokens:
        cap = max(4, cap // 2)
        ring = decimate(ring, cap)
        truncated = True
    return ring, truncated


def _bbox_of(lonlat_points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    lons = [p[0] for p in lonlat_points]
    lats = [p[1] for p in lonlat_points]
    return min(lons), min(lats), max(lons), max(lats)


def _clamp_ring_to_bbox(
    ring: list[tuple[float, float]], bbox: tuple[float, float, float, float]
) -> list[tuple[float, float]]:
    xmin, ymin, xmax, ymax = bbox
    return [(min(max(lon, xmin), xmax), min(max(lat, ymin), ymax)) for lon, lat in ring]


def _base_cell_m(radius_for_cell_m: float) -> float:
    """Starting cell size: coarser for a larger isochrone so the trace stays
    cheap, but never finer than CONCAVE_CELL_MIN_M so it doesn't fragment
    into noise at small radii. `concave_boundary` may coarsen past this when
    the graph's node spacing demands it (see CONCAVE_MIN_CONNECTED_FRACTION).
    """
    return max(CONCAVE_CELL_MIN_M, radius_for_cell_m / CONCAVE_CELL_DIVISOR)


def _largest_connected_fraction(occupied: set[tuple[int, int]]) -> float:
    """Share of `occupied` in its largest 4-connected component (0.0 if empty).

    1.0 means every occupied cell reaches every other by side-adjacent
    steps — one blob, exactly what the boundary trace assumes. A small value
    means the cells are scattered dust the trace cannot join, which is the
    #389 failure: the "longest" loop is then just some single cell's square.
    """
    if not occupied:
        return 0.0
    seen: set[tuple[int, int]] = set()
    largest = 0
    for cell in occupied:
        if cell in seen:
            continue
        stack = [cell]
        seen.add(cell)
        size = 0
        while stack:
            cx, cy = stack.pop()
            size += 1
            for neighbor in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if neighbor in occupied and neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        largest = max(largest, size)
    return largest / len(occupied)


def _grid_bucket(
    reached_coords: list[tuple[float, float]],  # (lat, lon)
    origin_lat: float,
    origin_lon: float,
    radius_for_cell_m: float,
    cell_m: float | None = None,
) -> tuple[set[tuple[int, int]], float, float]:
    """Occupied (cx, cy) grid cells for reached_coords, plus the cell size in degrees.

    Cell size defaults to _base_cell_m(radius_for_cell_m); pass `cell_m` to
    bucket at an explicit size (concave_boundary does this while coarsening).
    Cells are indexed relative to (origin_lat, origin_lon) using a single
    (origin-latitude) meters-per-degree scale, not each node's own latitude,
    so the grid stays a true regular lattice.
    """
    if cell_m is None:
        cell_m = _base_cell_m(radius_for_cell_m)
    mpd_lat = 110_540.0
    mpd_lon = 111_320.0 * max(math.cos(math.radians(origin_lat)), 1e-6)
    cell_lat_deg = cell_m / mpd_lat
    cell_lon_deg = cell_m / mpd_lon
    occupied: set[tuple[int, int]] = set()
    for node_lat, node_lon in reached_coords:
        cx = math.floor((node_lon - origin_lon) / cell_lon_deg)
        cy = math.floor((node_lat - origin_lat) / cell_lat_deg)
        occupied.add((cx, cy))
    return occupied, cell_lon_deg, cell_lat_deg


def _trace_cell_boundary(occupied: set[tuple[int, int]]) -> list[tuple[int, int]] | None:
    """Longest closed boundary loop (grid-vertex integer coords) around occupied's union.

    Standard square/marching-squares-style contour trace: every occupied
    cell contributes a directed unit edge for each side that borders a
    non-occupied cell, oriented (south: +x, east: +y, north: -x, west: -y)
    so the occupied interior is always on the edge's left — the usual CCW
    boundary-tracing convention. The directed edges chain head-to-tail into
    one or more closed loops; if the occupied region isn't simply connected
    (rare here, since reached nodes come from one connected graph
    component) multiple loops can result, and the longest one is returned.
    Returns None if there's nothing to trace (occupied is empty).
    """
    out_edges: dict[tuple[int, int], list[tuple[int, int]]] = {}

    def add(a: tuple[int, int], b: tuple[int, int]) -> None:
        out_edges.setdefault(a, []).append(b)

    for cx, cy in occupied:
        if (cx, cy - 1) not in occupied:
            add((cx, cy), (cx + 1, cy))  # south
        if (cx + 1, cy) not in occupied:
            add((cx + 1, cy), (cx + 1, cy + 1))  # east
        if (cx, cy + 1) not in occupied:
            add((cx + 1, cy + 1), (cx, cy + 1))  # north
        if (cx - 1, cy) not in occupied:
            add((cx, cy + 1), (cx, cy))  # west

    if not out_edges:
        return None

    visited: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    loops: list[list[tuple[int, int]]] = []
    for start in list(out_edges.keys()):
        for first_next in list(out_edges[start]):
            if (start, first_next) in visited:
                continue
            loop = [start]
            cur, nxt = start, first_next
            ok = True
            while True:
                visited.add((cur, nxt))
                loop.append(nxt)
                if nxt == start:
                    break
                candidates = out_edges.get(nxt)
                if not candidates:
                    ok = False
                    break
                chosen = next((c for c in candidates if (nxt, c) not in visited), None)
                if chosen is None:
                    ok = False
                    break
                cur, nxt = nxt, chosen
            if ok:
                loops.append(loop)
    if not loops:
        return None
    return max(loops, key=len)


def concave_boundary(
    reached_coords: list[tuple[float, float]],  # (lat, lon)
    origin_lat: float,
    origin_lon: float,
    radius_for_cell_m: float,
) -> list[tuple[float, float]] | None:
    """Closed (lon, lat) boundary ring of reached_coords' occupied-cell union, or None.

    The cell size starts at _base_cell_m() and doubles while the occupied
    cells stay too scattered to trace as one region — see
    CONCAVE_MIN_CONNECTED_FRACTION for why a cell finer than the graph's node
    spacing otherwise yields one arbitrary cell's square (#389).

    None means the trace found no loop, or the cells never joined up even at
    CONCAVE_MAX_CELL_DOUBLINGS — callers fall back to the convex hull, which
    is honest about covering more than the concave shape would.
    """
    cell_m = _base_cell_m(radius_for_cell_m)
    occupied, cell_lon_deg, cell_lat_deg = _grid_bucket(
        reached_coords, origin_lat, origin_lon, radius_for_cell_m, cell_m
    )
    for _ in range(CONCAVE_MAX_CELL_DOUBLINGS):
        if _largest_connected_fraction(occupied) >= CONCAVE_MIN_CONNECTED_FRACTION:
            break
        cell_m *= 2.0
        occupied, cell_lon_deg, cell_lat_deg = _grid_bucket(
            reached_coords, origin_lat, origin_lon, radius_for_cell_m, cell_m
        )
    else:
        if _largest_connected_fraction(occupied) < CONCAVE_MIN_CONNECTED_FRACTION:
            return None

    loop = _trace_cell_boundary(occupied)
    if not loop:
        return None
    return [(origin_lon + px * cell_lon_deg, origin_lat + py * cell_lat_deg) for px, py in loop]


def _build_polygon(
    reached_coords: list[tuple[float, float]],  # (lat, lon)
    origin_lat: float,
    origin_lon: float,
    max_radius_m: float,
) -> tuple[list[tuple[float, float]], str, bool]:
    """(ring, polygon_method, truncated) for the reached-node set.

    ring is open (first != last) and, whichever method produced it, is
    guaranteed to sit within reached_coords' own bounding box — i.e. never
    larger than the old convex hull's bbox, even after grid bucketing pads
    edge cells slightly beyond their node's exact position.
    """
    lonlat_points = [(lon_, lat_) for lat_, lon_ in reached_coords]
    if len(reached_coords) < CONCAVE_MIN_NODES:
        ring, truncated = _convex_polygon(lonlat_points)
        return ring, "convex_hull", truncated

    raw_ring = concave_boundary(reached_coords, origin_lat, origin_lon, max(max_radius_m, 1.0))
    if raw_ring is None:
        ring, truncated = _convex_polygon(lonlat_points)
        return ring, "convex_hull", truncated

    budget_tokens = budget.token_budget()
    geojson_ring = [[lon_, lat_] for lon_, lat_ in raw_ring]
    simplified = simplify.simplify_geometry(
        {"type": "Polygon", "coordinates": [geojson_ring]}, max_tokens=budget_tokens
    )
    simplified_ring = [tuple(p) for p in simplified["geometry"]["coordinates"][0]]
    if len(simplified_ring) > 1 and simplified_ring[0] == simplified_ring[-1]:
        simplified_ring = simplified_ring[:-1]  # _ring_to_geojson re-closes it
    bbox = _bbox_of(lonlat_points)
    ring = _clamp_ring_to_bbox(simplified_ring, bbox)
    truncated = simplified["kept_points"] < simplified["original_points"]
    return ring, "concave_boundary", truncated


class _GraphCacheEntry:
    __slots__ = ("bbox", "graph")

    def __init__(self, bbox: tuple[float, float, float, float], graph: Graph):
        self.bbox = bbox
        self.graph = graph


_graph_cache: "OrderedDict[tuple, _GraphCacheEntry]" = OrderedDict()
_graph_cache_lock = threading.Lock()


def _bbox_contains(
    outer: tuple[float, float, float, float], inner: tuple[float, float, float, float]
) -> bool:
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def _graph_cache_speed_tag(mode: str, speed_m_s: float | None) -> str:
    """Cache-key discriminator for whether a graph's edge weights are speed-independent.

    walk/cycle graphs store plain length_m regardless of speed_m_s (the
    speed is only applied at dijkstra time), so every speed_m_s value for
    those modes shares one cache slot. Only a speed_m_s-less "drive" graph
    bakes per-edge time weights from speed_limits/class defaults — an
    explicit speed_m_s override for drive falls back to the same
    speed-independent length_m representation as walk/cycle.
    """
    return "baked" if (mode == "drive" and speed_m_s is None) else "raw"


def _graph_cache_avoid_tag(mode: str, avoid: Iterable[str] = ()) -> str:
    """Cache-key discriminator for an avoid set (#425): "" when it changes nothing.

    An avoiding graph is a *different graph* — fewer edges, different
    shortest paths — so it can never share a cache slot (memory or disk)
    with the plain one. But the tag is built from the classes the avoid set
    actually removes beyond what the mode already excludes, not from the
    caller's raw list, so avoid=["motorway"] on walk/cycle (which exclude
    motorway/trunk outright) is a genuine no-op that reuses the plain
    graph rather than building an identical copy under a second key.
    """
    extra = _avoid_expanded(avoid) - set(MODE_CONFIG[mode]["excluded_classes"])
    return "-".join(sorted(extra))


def _graph_cache_tile(lat: float, lon: float, tile_deg: float = 0.05) -> tuple[int, int]:
    return math.floor(lat / tile_deg), math.floor(lon / tile_deg)


def clear_graph_cache() -> None:
    """Drop every in-memory cached graph. Used by tests; safe to call anytime.

    Does not delete on-disk graphs — that is the point of #330: a process
    restart (or this call) still loads a persisted walk graph instead of
    rebuilding.
    """
    with _graph_cache_lock:
        _graph_cache.clear()


def _graph_disk_root(release_key: str) -> Path:
    """Sibling of theme tile dirs: {cache_dir}/{release}/graphs/."""
    return cache.cache_dir() / release_key / GRAPH_DISK_SUBDIR


def _graph_disk_name(
    mode: str,
    speed_tag: str,
    tile: tuple[int, int],
    radius_m: float,
    has_shapes: bool,
    avoid_tag: str = "",
) -> str:
    """Persist filename. An avoid graph (#425) gets an "_avoid-..." suffix.

    The suffix is appended rather than woven into the stem so every graph
    persisted before #425 keeps its exact filename and stays reusable. It
    also means the plain-graph glob prefix still matches avoid files, so
    every candidate is filtered through _disk_name_avoid_tag below — a
    plain request must never be served an avoiding graph.
    """
    ty, tx = tile
    flag = "s" if has_shapes else "n"
    name = f"{mode}_{speed_tag}_{flag}_r{int(round(radius_m))}_t{ty}_{tx}"
    if avoid_tag:
        name = f"{name}_{GRAPH_DISK_AVOID_MARKER}{avoid_tag}"
    return f"{name}.pkl"


def _disk_name_avoid_tag(name: str) -> str:
    """The avoid tag a persisted graph's filename encodes ("" for a plain graph)."""
    stem = name[: -len(".pkl")] if name.endswith(".pkl") else name
    marker_at = stem.find(f"_{GRAPH_DISK_AVOID_MARKER}")
    if marker_at < 0:
        return ""
    return stem[marker_at + len(GRAPH_DISK_AVOID_MARKER) + 1 :]


def _evict_disk_graphs(root: Path) -> None:
    """Own file-count cap — never walks tile_*.parquet."""
    try:
        files = [f for f in root.glob("*.pkl") if f.is_file()]
    except OSError:
        return
    files.sort(key=lambda f: f.stat().st_mtime)
    while len(files) > GRAPH_DISK_MAX_FILES:
        old = files.pop(0)
        for stale in (old, _graph_disk_index_path(old)):
            try:
                stale.unlink()
            except OSError:
                pass


def _graph_disk_index_path(path: Path) -> Path:
    """The sidecar index next to a persisted graph: `<name>.pkl.json`.

    The pickle carries its own bbox, but reading it means unpickling the
    whole graph — and the disk lookup has to test every candidate file in
    the tile until one covers the query, twice per cold route (the
    graph_is_cached peek, then the build). The sidecar holds just what the
    lookup needs to rule a file in or out (bbox, has_shapes, format) so only
    the matching file is ever unpickled.
    """
    return path.with_name(path.name + ".json")


def _write_graph_disk_index(
    path: Path, bbox: tuple[float, float, float, float], has_shapes: bool
) -> None:
    """Atomic best-effort sidecar write. `size` pins it to the pickle it
    describes: a persist that overwrites the pickle rewrites the sidecar
    right after, and a reader that sees the old sidecar against the new
    file (different size) treats it as absent rather than trusting it."""
    index_path = _graph_disk_index_path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return
    payload = {
        "format": GRAPH_DISK_FORMAT,
        "bbox": [float(v) for v in bbox],
        "has_shapes": bool(has_shapes),
        "size": size,
    }
    tmp = index_path.with_name(index_path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, index_path)
    except OSError as e:
        logger.debug("graph index write failed for %s: %s", index_path, e)
        try:
            tmp.unlink()
        except OSError:
            pass


def _read_graph_disk_index(path: Path) -> dict | None:
    """The sidecar for `path` as {"bbox": tuple, "has_shapes": bool}, or None
    when there is none, it is unreadable, malformed, from another format,
    or describes a different (older) pickle than the one on disk now."""
    index_path = _graph_disk_index_path(path)
    try:
        with open(index_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        size = path.stat().st_size
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("format") != GRAPH_DISK_FORMAT:
        return None
    if payload.get("size") != size:
        return None
    bbox = payload.get("bbox")
    has_shapes = payload.get("has_shapes")
    if not (isinstance(bbox, list) and len(bbox) == 4) or not isinstance(has_shapes, bool):
        return None
    try:
        bbox_t = tuple(float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    return {"bbox": bbox_t, "has_shapes": has_shapes}


def _persist_graph_to_disk(
    key_prefix: tuple,
    lat: float,
    lon: float,
    radius_m: float,
    bbox: tuple[float, float, float, float],
    graph: Graph,
) -> None:
    """Atomic pickle next to tiles. Never holds conn_lock. Best-effort."""
    if not cache.enabled() or graph.node_count() == 0:
        return
    release_key, _upstream, mode, speed_tag, avoid_tag = key_prefix
    root = _graph_disk_root(release_key)
    path = root / _graph_disk_name(
        mode, speed_tag, _graph_cache_tile(lat, lon), radius_m, graph.has_shapes, avoid_tag
    )
    payload = {
        "format": GRAPH_DISK_FORMAT,
        "bbox": bbox,
        "radius_m": radius_m,
        "graph": graph,
    }
    tmp = path.with_name(path.name + ".tmp")

    def _write_disk() -> None:
        try:
            # Private to this user: the files inside are unpickled on load
            # (see _graph_file_is_trusted), so nobody else may plant one here.
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(tmp, "wb") as fh:
                pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, path)
            _write_graph_disk_index(path, bbox, graph.has_shapes)
            _evict_disk_graphs(root)
        except Exception as e:  # noqa: BLE001 - persist must not fail the route
            logger.warning("graph persist failed for %s: %s", path, e)
            try:
                tmp.unlink()
            except OSError:
                pass

    if graph.node_count() > 25_000:
        threading.Thread(target=_write_disk, daemon=True, name="graph-persist").start()
    else:
        _write_disk()


def _graph_file_is_trusted(path: Path, st: os.stat_result) -> str | None:
    """Why `path` must not be unpickled, or None when it may be.

    pickle.load runs whatever the file says, so a graph file is only ever
    loaded when it could only have been written by this process's user:
    it must be a regular file owned by the current uid and writable by no
    one else (group/world write bits clear). Windows has no uid/mode
    model worth checking (st_uid is always 0 there), so the check is
    skipped where os.getuid is absent.
    """
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if not hasattr(os, "getuid"):
        return None
    if st.st_uid != os.getuid():
        return f"owned by uid {st.st_uid}, not {os.getuid()}"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return f"group/world writable (mode {stat.S_IMODE(st.st_mode):o})"
    return None


def _load_one_graph_file(path: Path) -> tuple[tuple[float, float, float, float], Graph] | None:
    try:
        with open(path, "rb") as fh:
            # stat the open descriptor, not the path, so the file checked is
            # the file read (no swap between the two).
            reason = _graph_file_is_trusted(path, os.fstat(fh.fileno()))
            if reason is not None:
                logger.warning("graph cache file %s refused (%s); will rebuild", path, reason)
                return None
            payload = pickle.load(fh)
    except Exception:  # noqa: BLE001 - corrupt/unreadable file: rebuild
        logger.warning("graph load failed for %s; will rebuild", path, exc_info=True)
        return None
    if not isinstance(payload, dict) or payload.get("format") != GRAPH_DISK_FORMAT:
        return None
    graph = payload.get("graph")
    bbox = payload.get("bbox")
    if not isinstance(graph, Graph):
        return None
    if isinstance(bbox, list):
        bbox = tuple(bbox)
    if not (isinstance(bbox, tuple) and len(bbox) == 4):
        return None
    return bbox, graph


def _load_graph_from_disk(
    key_prefix: tuple,
    needed_bbox: tuple[float, float, float, float],
    want_shapes: bool,
    lat: float,
    lon: float,
) -> tuple[tuple[float, float, float, float], Graph] | None:
    """Load a persisted graph whose bbox covers this query, if any.

    Tries the exact tile filename first, then scans the small graphs dir
    (capped at GRAPH_DISK_MAX_FILES). A shapeless file never satisfies
    want_shapes=True — same subsumption rule as the in-memory LRU. A file
    whose avoid tag isn't this request's is skipped outright (#425): unlike
    shapes, an avoid set is not a subsumption dimension in either direction
    (an avoiding graph is missing edges a plain request needs, and a plain
    graph carries edges an avoiding request asked to be rid of).
    """
    if not cache.enabled():
        return None
    release_key, _upstream, mode, speed_tag, avoid_tag = key_prefix
    root = _graph_disk_root(release_key)
    if not root.is_dir():
        return None
    prefix = f"{mode}_{speed_tag}_"
    tile = _graph_cache_tile(lat, lon)
    cap_m = MODE_CONFIG[mode]["max_radius_m"]
    preferred = [
        root
        / _graph_disk_name(
            mode, speed_tag, tile, min(r * GRAPH_CACHE_MARGIN, cap_m), shapes, avoid_tag
        )
        for r in (WALK_MAX_RADIUS_M, 5000.0, 8000.0)
        for shapes in (True, False)
    ]
    seen: set[Path] = set()
    candidates: list[Path] = []
    for path in preferred:
        if path.is_file() and path not in seen:
            seen.add(path)
            candidates.append(path)
    try:
        others = sorted(root.glob(f"{prefix}*.pkl"), key=lambda f: -f.stat().st_mtime)
    except OSError:
        others = []
    for path in others:
        if path not in seen:
            seen.add(path)
            candidates.append(path)
    for path in candidates:
        if _disk_name_avoid_tag(path.name) != avoid_tag:
            continue
        # Sidecar first (#330 follow-up): rule the file out on bbox/shapes
        # without unpickling it. A file persisted before the sidecar existed
        # takes the old unpickle path once and gets its sidecar written
        # from what it loaded, so the next lookup can skip it cheaply.
        index = _read_graph_disk_index(path)
        if index is not None:
            if want_shapes and not index["has_shapes"]:
                continue
            if not _bbox_contains(index["bbox"], needed_bbox):
                continue
        loaded = _load_one_graph_file(path)
        if loaded is None:
            continue
        bbox, graph = loaded
        if index is None:
            _write_graph_disk_index(path, bbox, graph.has_shapes)
        if want_shapes and not graph.has_shapes:
            continue
        if _bbox_contains(bbox, needed_bbox):
            logger.debug("graph cache disk hit %s", path.name)
            return bbox, graph
    return None


def _store_graph_in_memory(
    key_prefix: tuple,
    lat: float,
    lon: float,
    extraction_bbox: tuple[float, float, float, float],
    graph: Graph,
) -> None:
    """Park `graph` in the LRU unless an entry already subsumes it.

    The slot key is (key_prefix, extraction bbox), not the 0.05° tile the
    graph was centred in: keying on the tile let a small graph built in the
    same tile *replace* a larger cached one — autowarm's 5 km walk graph
    evicted by a 400 m foreground build that raced it — and the next route
    rebuilt the metro. Subsumption now runs both ways at insert time, with
    the same shapes rule the lookup uses (a shape-bearing graph satisfies
    any request, a shapeless one only want_shapes=False):

    - an existing entry whose bbox contains the new one, and which has
      shapes if the new one does, already answers every query the new
      graph could; it is bumped to most-recent and the new graph dropped;
    - existing entries the new bbox contains, which the new graph can
      stand in for shapes-wise, are evicted so the area is not held twice.
    """
    with _graph_cache_lock:
        key = (*key_prefix, extraction_bbox)
        subsumed: list[tuple] = []
        for existing_key, entry in _graph_cache.items():
            if existing_key[: len(key_prefix)] != key_prefix:
                continue
            if _bbox_contains(entry.bbox, extraction_bbox) and (
                entry.graph.has_shapes or not graph.has_shapes
            ):
                _graph_cache.move_to_end(existing_key)
                return
            if _bbox_contains(extraction_bbox, entry.bbox) and (
                graph.has_shapes or not entry.graph.has_shapes
            ):
                subsumed.append(existing_key)
        for existing_key in subsumed:
            _graph_cache.pop(existing_key, None)
        _graph_cache[key] = _GraphCacheEntry(extraction_bbox, graph)
        _graph_cache.move_to_end(key)
        while len(_graph_cache) > GRAPH_CACHE_MAXSIZE:
            _graph_cache.popitem(last=False)


def _memory_lookup_locked(
    key_prefix: tuple,
    needed_bbox: tuple[float, float, float, float],
    want_shapes: bool,
    touch: bool,
) -> Graph | None:
    """The LRU scan behind every in-memory lookup. Caller holds _graph_cache_lock."""
    for key, entry in _graph_cache.items():
        if key[: len(key_prefix)] != key_prefix:
            continue
        if want_shapes and not entry.graph.has_shapes:
            continue
        if _bbox_contains(entry.bbox, needed_bbox):
            if touch:
                _graph_cache.move_to_end(key)
            return entry.graph
    return None


class _InflightBuild:
    """One graph build in progress: the extraction bbox it will cover, whether
    it carries shapes, and the event its waiters block on."""

    __slots__ = ("bbox", "want_shapes", "done")

    def __init__(self, bbox: tuple[float, float, float, float], want_shapes: bool):
        self.bbox = bbox
        self.want_shapes = want_shapes
        self.done = threading.Event()


# Single-flight registry: (*key_prefix, extraction_bbox, want_shapes) -> build.
# Without it, N concurrent cold requests for one area each ran their own
# S3 extraction + Python build and then queued on db.conn_lock behind each
# other; the last one to finish was the one whose graph ended up cached.
_inflight_builds: dict[tuple, _InflightBuild] = {}
_inflight_lock = threading.Lock()


def _find_inflight_build_locked(
    key_prefix: tuple,
    needed_bbox: tuple[float, float, float, float],
    want_shapes: bool,
) -> _InflightBuild | None:
    """A build already running whose result would satisfy this lookup
    (same subsumption rule as the LRU). Caller holds _inflight_lock."""
    for key, build in _inflight_builds.items():
        if key[: len(key_prefix)] != key_prefix:
            continue
        if want_shapes and not build.want_shapes:
            continue
        if _bbox_contains(build.bbox, needed_bbox):
            return build
    return None


def _bbox_overlaps(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def graph_build_in_flight(lat: float, lon: float, radius_m: float, mode: str) -> bool:
    """True if some thread is currently building a `mode` graph whose
    extraction bbox overlaps the one a build at (lat, lon, radius_m) would
    cover — any release, speed baking or avoid set. autowarm's yield check:
    a background metro warm must not start a second extraction, and a
    second fight for conn_lock, on top of the foreground build a user is
    waiting on. Cheap: a scan of the (tiny) in-flight registry, no I/O."""
    if mode not in MODE_CONFIG:
        return False
    if not (_is_finite_number(lat) and _is_finite_number(lon) and _is_finite_number(radius_m)):
        return False
    bbox = _bbox_around(lat, lon, max(0.0, float(radius_m)))
    with _inflight_lock:
        for key, build in _inflight_builds.items():
            # key_prefix layout: (release, upstream, mode, speed_tag, avoid_tag).
            if key[2] != mode:
                continue
            if _bbox_overlaps(build.bbox, bbox):
                return True
    return False


def _memory_graph_for(
    lat: float,
    lon: float,
    extraction_radius_m: float,
    mode: str,
    speed_m_s: float | None,
    want_shapes: bool = False,
    *,
    touch: bool = True,
    avoid: Iterable[str] = (),
) -> Graph | None:
    """In-memory LRU hit whose bbox covers this extraction, or None.

    touch=False is the peek path — it must not bump LRU.
    """
    release_key = release.resolve_release()
    upstream = _upstream_glob()
    key_prefix = (
        release_key,
        upstream,
        mode,
        _graph_cache_speed_tag(mode, speed_m_s),
        _graph_cache_avoid_tag(mode, avoid),
    )
    needed_bbox = _bbox_around(lat, lon, extraction_radius_m)
    with _graph_cache_lock:
        return _memory_lookup_locked(key_prefix, needed_bbox, want_shapes, touch)


def graph_is_cached(
    lat: float,
    lon: float,
    mode: str,
    radius_m: float | None = None,
    *,
    want_shapes: bool = False,
    speed_m_s: float | None = None,
    avoid: Iterable[str] = (),
) -> bool:
    """True if a street graph covering this point (or radius) is already built.

    Peeks the in-memory LRU and the on-disk persist (#330). A disk hit is
    parked in the LRU so a follow-up route() does not unpickle twice. Does
    not extract a new graph. A miss is False, not an error. radius_m=None
    means "is this point inside any cached graph for mode".

    avoid (#425) is part of the identity of the graph being looked for, in
    memory and on disk alike: an avoid set whose graph has never been built
    here is a miss even when the plain graph for the same area is warm, so
    the needs_confirm gates above this call still ask before paying for the
    cold build. An avoid set the mode already excludes tags as plain (see
    _graph_cache_avoid_tag), so it hits the warm graph like any other
    no-op argument. An invalid avoid value is False, not an error — same
    convention as an unknown mode.
    """
    if mode not in MODE_CONFIG:
        return False
    try:
        avoid_classes = normalize_avoid(avoid)
    except ValueError:
        return False
    if not _is_finite_number(lat) or not _is_finite_number(lon):
        return False
    if radius_m is not None and not _is_finite_number(radius_m):
        return False
    r = 0.0 if radius_m is None else float(radius_m)
    memory_hit = _memory_graph_for(
        lat, lon, r, mode, speed_m_s, want_shapes, touch=False, avoid=avoid_classes
    )
    if memory_hit is not None:
        return True
    release_key = release.resolve_release()
    upstream = _upstream_glob()
    key_prefix = (
        release_key,
        upstream,
        mode,
        _graph_cache_speed_tag(mode, speed_m_s),
        _graph_cache_avoid_tag(mode, avoid_classes),
    )
    needed_bbox = _bbox_around(lat, lon, r)
    loaded = _load_graph_from_disk(key_prefix, needed_bbox, want_shapes, lat, lon)
    if loaded is None:
        return False
    # Peek already paid the unpickle. Park it in the LRU so the follow-up
    # route() hits memory instead of loading the same file again.
    extraction_bbox, graph = loaded
    _store_graph_in_memory(key_prefix, lat, lon, extraction_bbox, graph)
    return True


def isochrone_graph_is_cached(
    lat: float,
    lon: float,
    minutes: float,
    mode: str,
    speed_m_s: float | None = None,
    radius_m: float | None = None,
) -> bool:
    """True if isochrone(lat, lon, minutes, mode, ...) would reuse a cached graph.

    Mirrors isochrone()'s own extraction-radius derivation (auto_radius,
    capped at the mode's max_radius_m) so a caller can cheaply check "would
    this need a cold build" without running the Dijkstra search itself —
    issue #350's per-anchor confirm gate for suggest_areas. A bad mode or
    non-finite/non-positive minutes is False, not an error (mirrors
    graph_is_cached/route_graph_is_cached).
    """
    if mode not in MODE_CONFIG:
        return False
    if not _is_finite_number(lat) or not _is_finite_number(lon):
        return False
    if not _is_finite_number(minutes) or minutes <= 0:
        return False
    config = MODE_CONFIG[mode]
    max_radius_m = config["max_radius_m"]
    max_seconds = minutes * 60
    const_speed = speed_m_s if speed_m_s is not None else config["default_speed_m_s"]
    buffer_speed = const_speed if const_speed is not None else DRIVE_FASTEST_CLASS_SPEED_M_S
    auto_radius = min(max_seconds * buffer_speed * RADIUS_BUFFER, max_radius_m)
    extraction_radius = radius_m if radius_m is not None else auto_radius
    if extraction_radius > max_radius_m:
        return False
    return graph_is_cached(lat, lon, mode, radius_m=extraction_radius, speed_m_s=speed_m_s)


def route_graph_is_cached(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    mode: str,
    *,
    want_shapes: bool = False,
    avoid: Iterable[str] = (),
) -> bool:
    """True if this A→B route would reuse a cached street graph.

    Uses the same midpoint and extraction radius route() would ask for, so
    a True here means the next route() call will not extract. avoid (#425)
    is forwarded because it selects a different graph — see graph_is_cached.
    """
    if mode not in MODE_CONFIG:
        return False
    for value in (from_lat, from_lon, to_lat, to_lon):
        if not _is_finite_number(value):
            return False
    straight_line_m = _haversine_m(from_lat, from_lon, to_lat, to_lon)
    if straight_line_m > ROUTE_MAX_STRAIGHT_LINE_M[mode]:
        return False
    center_lat, center_lon = _midpoint(from_lat, from_lon, to_lat, to_lon)
    base_radius_m = max(straight_line_m / 2.0 * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M)
    return graph_is_cached(
        center_lat,
        center_lon,
        mode,
        radius_m=base_radius_m,
        want_shapes=want_shapes,
        avoid=avoid,
    )


def stops_graph_needs_cold_build(stops: list[tuple[float, float]], mode: str) -> bool:
    """True if an optimize_route over this stop set would extract a new graph.

    The multi-stop twin of route_graph_is_cached, stated the way the confirm
    gate needs it — "will this call pay for a build" rather than "is
    something cached" — because the two are not opposites here: a stop set
    optimize_route rejects outright has no cached graph and still builds
    nothing. Same center and base radius _snap_and_cost_stops would ask for
    (via _stops_extraction_geometry), so a False means the next
    optimize_route does not extract. ONE check for the whole stop set,
    because ONE graph covers the whole stop set — that is what lets the gate
    ask once per call rather than once per leg (#423).

    Anything the call is about to refuse on its own — a bad mode, a bad stop
    count, a non-finite coordinate, a span past the mode's cap — is False,
    not an error: those return their own structured error before any
    extraction, and asking the user to confirm a build that will never
    happen would be the wrong question.
    """
    if mode not in MODE_CONFIG:
        return False
    if not OPTIMIZE_MIN_STOPS <= len(stops) <= OPTIMIZE_MAX_STOPS:
        return False
    for lat, lon in stops:
        if not _is_finite_number(lat) or not _is_finite_number(lon):
            return False
    points = [(float(lat), float(lon)) for lat, lon in stops]
    try:
        center_lat, center_lon, base_radius_m = _stops_extraction_geometry(points, mode)
    except RouteTooLong:
        return False
    return not graph_is_cached(center_lat, center_lon, mode, radius_m=base_radius_m)


def _get_or_build_graph(
    lat: float,
    lon: float,
    extraction_radius_m: float,
    mode: str,
    speed_m_s: float | None,
    want_shapes: bool = False,
    radius_cap_m: float | None = None,
    avoid: Iterable[str] = (),
    pad: bool = True,
) -> Graph:
    """build_graph(...), reusing a cached graph when possible (#39).

    A cached graph is reused when its (deliberately over-fetched, by
    GRAPH_CACHE_MARGIN) extraction bbox fully contains the bbox this query
    actually needs, and the cache key (release, upstream source, mode,
    speed-baking, avoid overlay) matches exactly. Memory is checked first; on a miss the
    on-disk walk-graph sibling is tried before rebuild (#330). On a miss,
    a fresh graph is built for
    GRAPH_CACHE_MARGIN x the requested radius (capped at radius_cap_m) so
    nearby repeat queries are likely to hit next time, and stored, evicting
    the least-recently-used entry once the cache exceeds GRAPH_CACHE_MAXSIZE.

    want_shapes is a *subsumption* dimension, not part of the cache key. Edge
    shapes are only read by route(include_path=True), while isochrone — which
    dominates the cache — never touches them, so building them unconditionally
    charged every isochrone ~31% extra graph memory across up to
    GRAPH_CACHE_MAXSIZE cached graphs. But keying on want_shapes instead would
    store the same area twice, and a plain want_shapes-in-the-key miss risks
    the opposite failure: quietly handing a shapeless graph to a path request,
    whose line would then chord every curve while reporting 0.0 deviation.

    So a shape-bearing graph satisfies *any* request, and a shapeless one only
    satisfies want_shapes=False. A path request that finds only a shapeless
    entry rebuilds with shapes and overwrites it (same cache key), upgrading
    the area for everyone rather than doubling it. Lazy in-place enrichment
    isn't available: the shape vertices come from the source segment geometry,
    which the Graph doesn't retain, so "computing them later" is the same
    upstream scan the rebuild does — with the honesty of going through
    build_graph.

    radius_cap_m defaults to the mode's MODE_CONFIG max_radius_m; optimize_route
    passes the wider STOPS_MAX_EXTRACTION_RADIUS_M for n >= 3 stop sets (see
    that constant). The cap is applied to the GRAPH_CACHE_MARGIN padding only
    — an extraction_radius_m that already exceeds it raises RadiusTooLarge
    rather than being silently clamped down to a circle that no longer covers
    what the caller asked for.

    pad=False extracts exactly extraction_radius_m (still capped) with no
    GRAPH_CACHE_MARGIN: the widen-and-retry loops pass it on their final,
    already-widened radius — see ROUTE_RADIUS_RETRY_FACTOR. Lookup is
    unchanged; only a miss's build size is.
    """
    release_key = release.resolve_release()
    upstream = _upstream_glob()
    key_prefix = (
        release_key,
        upstream,
        mode,
        _graph_cache_speed_tag(mode, speed_m_s),
        _graph_cache_avoid_tag(mode, avoid),
    )
    needed_bbox = _bbox_around(lat, lon, extraction_radius_m)

    with _graph_cache_lock:
        graph = _memory_lookup_locked(key_prefix, needed_bbox, want_shapes, touch=True)
    if graph is not None:
        return graph

    # The memory miss is checked before the cap so a cached wider graph
    # (optimize_route's STOPS_MAX_EXTRACTION_RADIUS_M) still serves a query
    # over the mode cap, exactly as before. No persisted file can cover a
    # bbox wider than the cap it was built under, so raising ahead of the
    # disk lookup loses nothing.
    cap_m = radius_cap_m if radius_cap_m is not None else MODE_CONFIG[mode]["max_radius_m"]
    if extraction_radius_m > cap_m:
        raise RadiusTooLarge(extraction_radius_m, cap_m)
    margin = GRAPH_CACHE_MARGIN if pad else 1.0
    padded_radius_m = min(extraction_radius_m * margin, cap_m)
    extraction_bbox = _bbox_around(lat, lon, padded_radius_m)

    # Single-flight: one build per area at a time. A caller that finds a
    # build already in flight whose extraction bbox covers its query waits
    # for that build and then re-reads memory (the builder stores before it
    # signals), instead of starting a second S3 extraction that would only
    # queue on conn_lock behind the first. A build that failed leaves the
    # waiter at a miss, and it then registers its own on the next pass —
    # and raises in its own right if the area really is unbuildable.
    while True:
        with _inflight_lock:
            other = _find_inflight_build_locked(key_prefix, needed_bbox, want_shapes)
            if other is None:
                mine = _InflightBuild(extraction_bbox, want_shapes)
                inflight_key = (*key_prefix, extraction_bbox, want_shapes)
                _inflight_builds[inflight_key] = mine
                break
        logger.debug("graph build for %s already in flight; waiting", key_prefix[2])
        other.done.wait()
        with _graph_cache_lock:
            graph = _memory_lookup_locked(key_prefix, needed_bbox, want_shapes, touch=True)
        if graph is not None:
            return graph

    try:
        loaded = _load_graph_from_disk(key_prefix, needed_bbox, want_shapes, lat, lon)
        if loaded is not None:
            disk_bbox, graph = loaded
            _store_graph_in_memory(key_prefix, lat, lon, disk_bbox, graph)
            return graph

        # Only forward an explicit cap: the default path keeps build_graph's
        # own MODE_CONFIG lookup.
        extra = {} if radius_cap_m is None else {"radius_cap_m": radius_cap_m}
        graph = build_graph(
            lat,
            lon,
            padded_radius_m,
            mode=mode,
            speed_m_s=speed_m_s,
            want_shapes=want_shapes,
            avoid=avoid,
            **extra,
        )
        # Persist off the lock — pickle I/O must not hold conn_lock either
        # (build_graph already released it). Memory insert is a short dict
        # write, and it happens before the in-flight event fires (finally)
        # so a waiter always finds the result.
        _persist_graph_to_disk(key_prefix, lat, lon, padded_radius_m, extraction_bbox, graph)
        _store_graph_in_memory(key_prefix, lat, lon, extraction_bbox, graph)
        return graph
    finally:
        with _inflight_lock:
            _inflight_builds.pop(inflight_key, None)
        mine.done.set()


def isochrone(
    lat: float,
    lon: float,
    minutes: float = 15,
    mode: str = "walk",
    speed_m_s: float | None = None,
    radius_m: float | None = None,
) -> dict:
    """Isochrone from (lat, lon) for `mode` ("walk", "cycle", or "drive").

    speed_m_s overrides the mode's default speed model with a single
    constant (bypassing speed_limits/class defaults for drive). radius_m
    overrides the auto-derived graph extraction radius; if given and it
    exceeds the mode's cap (MODE_CONFIG[mode]["max_radius_m"]), raises
    RadiusTooLarge. Otherwise the extraction radius is derived from
    minutes/speed and silently capped — long isochrones may then
    undercount reachable nodes beyond the cap (documented follow-up:
    chained/paged graph extraction). Raises UnsupportedMode for an unknown
    mode string. minutes must be > 0 and radius_m (if given) must be >= 0,
    else raises ValueError.

    The polygon is a concave grid-boundary trace of reached nodes (#36),
    falling back to a convex hull when there are too few reached nodes to
    bucket meaningfully; either way the *stats* are exact, only the drawn
    shape approximates. The built graph is cached across calls (#39) —
    see _get_or_build_graph.
    """
    if minutes <= 0:
        raise ValueError("minutes must be greater than 0")
    if radius_m is not None and radius_m < 0:
        raise ValueError("radius_m must be non-negative")
    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    config = MODE_CONFIG[mode]
    max_radius_m = config["max_radius_m"]

    max_seconds = minutes * 60
    const_speed = speed_m_s if speed_m_s is not None else config["default_speed_m_s"]
    buffer_speed = const_speed if const_speed is not None else DRIVE_FASTEST_CLASS_SPEED_M_S
    # For drive with default variable speeds, DRIVE_FASTEST_CLASS_SPEED_M_S
    # (motorway pace, 27 m/s) is already a strict straight-line upper bound;
    # padding it again with RADIUS_BUFFER + GRAPH_CACHE_MARGIN over-fetches
    # 2.6x more area and frequently hits MAX_GRAPH_SEGMENTS in urban cores.
    radius_factor = 1.0 if const_speed is None else RADIUS_BUFFER
    auto_radius = min(max_seconds * buffer_speed * radius_factor, max_radius_m)
    extraction_radius = radius_m if radius_m is not None else auto_radius
    if extraction_radius > max_radius_m:
        raise RadiusTooLarge(extraction_radius, max_radius_m)

    from placeroot import pmtiles

    excluded_classes = sorted(_excluded_classes_for(mode, ()))
    bake_time = mode == "drive" and speed_m_s is None
    dijkstra_speed = 1.0 if bake_time else const_speed
    graph_truncated = False

    # Fast path: Rust frontier-driven incremental lazy-tiled Dijkstra over
    # transportation.pmtiles fetches only the ~20-28% of tiles actually touched
    # by the expanding travel-time wavefront (100% exact at z=14, 1 call).
    pm_iso = pmtiles.isochrone(
        lat,
        lon,
        extraction_radius,
        excluded_classes,
        mode,
        config["respects_oneway"],
        bake_time,
        max_seconds,
        dijkstra_speed,
        max_tiles=400,
    )
    if pm_iso is not None:
        (
            total_nodes,
            reached_count,
            max_radius_reached_m,
            reached_coords,
            graph_truncated,
        ) = pm_iso
        if total_nodes == 0:
            raise NoGraphNearby(lat, lon, extraction_radius, mode=mode)
    else:
        graph = _get_or_build_graph(
            lat,
            lon,
            extraction_radius,
            mode,
            speed_m_s,
            pad=extraction_radius <= 10_000.0,
        )
        if graph.node_count() == 0:
            raise NoGraphNearby(lat, lon, extraction_radius, mode=mode)

        source = snap_to_graph(graph, lat, lon)
        if source is None:
            raise NoGraphNearby(lat, lon, extraction_radius, mode=mode)

        dijkstra_speed_g = 1.0 if graph.weight_is_time else const_speed
        reached = dijkstra(graph, source, max_seconds, dijkstra_speed_g)
        reached_coords = [graph.coords[n] for n in reached]  # (lat, lon)
        reached_count = len(reached)
        graph_truncated = graph.truncated
        max_radius_reached_m = max(
            (_haversine_m(lat, lon, node_lat, node_lon) for node_lat, node_lon in reached_coords),
            default=0.0,
        )

    ring, polygon_method, truncated = _build_polygon(reached_coords, lat, lon, max_radius_reached_m)
    area_km2 = _polygon_area_m2(ring, lat, lon) / 1_000_000.0

    stats = {
        "reachable_nodes": reached_count,
        "max_radius_m": round(max_radius_reached_m, 1),
        "area_km2": round(area_km2, 4),
    }
    if graph_truncated:
        stats["graph_truncated"] = True
        stats["note"] = (
            "graph expansion hit the tile/wave cap; reachable area may be undercounted"
            if pm_iso is not None
            else f"graph extraction capped at {MAX_GRAPH_SEGMENTS} segments; "
            "reachable area may be undercounted"
        )

    result = {
        "center": {"lat": lat, "lon": lon},
        "minutes": minutes,
        "mode": mode,
        "speed_m_s": const_speed,
        "polygon": _ring_to_geojson(ring),
        "polygon_method": polygon_method,
        "stats": stats,
    }
    if truncated or graph_truncated:
        result["truncated"] = True
    return result


def _is_finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _midpoint(
    from_lat: float, from_lon: float, to_lat: float, to_lon: float
) -> tuple[float, float]:
    """(lat, lon) midpoint of two points, antimeridian-aware.

    A plain (from_lon + to_lon) / 2.0 is wrong near the +/-180 seam: for
    from_lon=179.99, to_lon=-179.99 (true midpoint ~180/-180) it gives
    ~0.0, on the opposite side of the globe. When the two longitudes are
    more than 180 degrees apart (the shorter path between them must cross
    the seam), unwrap by adding 360 to the smaller one before averaging,
    then re-wrap the result back into [-180, 180]. Latitude never needs
    this treatment. This is only the *center point* build_graph extracts
    around — _haversine_m (used for straight-line distance and dijkstra
    edge lengths) is already seam-correct on its own.
    """
    lat_mid = (from_lat + to_lat) / 2.0
    lon_a, lon_b = from_lon, to_lon
    if abs(lon_a - lon_b) > 180.0:
        if lon_a < lon_b:
            lon_a += 360.0
        else:
            lon_b += 360.0
    lon_mid = (lon_a + lon_b) / 2.0
    lon_mid = ((lon_mid + 180.0) % 360.0) - 180.0
    return lat_mid, lon_mid


_NATIVE_UNAVAILABLE = object()

# Searches a graph must serve before placeroot_native takes over its searches.
# Building the native CSR for a city-sized component costs about as much as one
# long Python search, so a graph asked once (a single route()) stays in Python,
# while a cached graph that serves repeated searches pays the build once.
NATIVE_MIN_SEARCHES = 2


def _native_state_for(graph: Graph) -> dict:
    """Per-graph state for placeroot_native's search: component labels and CSR parts.

    A search can never leave its weak component (connected_components follows
    edges both ways), so one CSR per component is exact, and a leg into an
    unreachable island costs nothing. The labels come from the memoized
    connected_components(), which reads only the undirected neighbour sets, so
    building this state does not touch the adjacency lists of unrelated
    components. Cleared by add_node / add_edge; never pickled (Graph.__getstate__).
    """
    state = graph.__dict__.get("_native_csr")
    if state is None:
        components = graph.connected_components()
        component_of: dict[str, int] = {}
        for number, members in enumerate(components):
            for node in members:
                component_of[node] = number
        state = {"component_of": component_of, "members": components, "parts": {}}
        graph._native_csr = state
    return state


def _native_part(graph: Graph, state: dict, number: int):
    """(nodes, index, csr) for weak component `number`, or None when it cannot be mirrored."""
    if number not in state["parts"]:
        state["parts"][number] = _build_native_part(graph, state["members"][number])
    return state["parts"][number]


def _build_native_part(graph: Graph, members_set: set[str]):
    """CSR over one weak component. nodes is sorted, so integer indices order exactly as
    the node-id strings do and the native heap breaks ties as the Python heap does.

    None (run the Python search instead) when an edge leads outside the component's
    adjacency, which only a malformed graph can produce: Python would fail with a
    KeyError there only if the search actually reached that node.
    """
    members = sorted(members_set)
    index = {node: i for i, node in enumerate(members)}
    indptr = [0]
    indices: list[int] = []
    weights: list[float] = []
    lengths: list[float] = []
    for node in members:
        if node not in graph.adjacency:
            return None
        for neighbor, weight, length_m in graph.adjacency[node]:
            position = index.get(neighbor)
            if position is None:
                return None
            indices.append(position)
            weights.append(weight)
            lengths.append(length_m)
        indptr.append(len(indices))
    return members, index, native.csr(indptr, indices, weights, lengths)


def _native_dijkstra(graph: Graph, source: str, target: str, speed_m_s: float, max_cost: float):
    """_dijkstra_path_to_target's answer from placeroot_native, or _NATIVE_UNAVAILABLE.

    Returns the same tuple (or None) the Python search returns. Nodes outside
    the graph and graphs that cannot be mirrored fall back to Python.
    """
    searches = graph.__dict__.get("_native_searches", 0) + 1
    graph._native_searches = searches
    if searches < NATIVE_MIN_SEARCHES:
        return _NATIVE_UNAVAILABLE
    state = _native_state_for(graph)
    component_of = state["component_of"]
    source_part = component_of.get(source)
    target_part = component_of.get(target)
    if source_part is None or target_part is None:
        return _NATIVE_UNAVAILABLE
    if source_part != target_part:
        return None
    part = _native_part(graph, state, source_part)
    if part is None:
        return _NATIVE_UNAVAILABLE
    nodes, index, csr = part
    hit = csr.dijkstra(index[source], index[target], speed_m_s, max_cost)
    if hit is None:
        return None
    elapsed, distance_m, path_idx, path_dist = hit
    return elapsed, distance_m, [(nodes[i], d) for i, d in zip(path_idx, path_dist)]


def _dijkstra_path_to_target(
    graph: Graph, source: str, target: str, speed_m_s: float, max_cost: float = math.inf
) -> tuple[float, float, list[tuple[str, float]]] | None:
    """(elapsed_seconds, distance_m, path) of the min-time path source->target, or None.

    Target-terminated Dijkstra: identical relaxation to dijkstra() (only
    outgoing adjacency entries are followed, so directed/one-way edges are
    respected the same way), but tracks a second, distance_m accumulator in
    lockstep with the time accumulator, and returns as soon as `target` is
    popped off the heap (i.e. settled — its shortest time is final, same
    early-exit correctness argument as any single-target Dijkstra). Returns
    None if the heap empties before `target` is reached, meaning target is
    unreachable from source in this graph (different component, or a
    one-way maze that only lets traffic flow away from it).

    max_cost bounds the search in the heap's own units (elapsed seconds at
    speed_m_s, i.e. plain weight when speed_m_s is 1.0): once the cheapest
    unsettled node costs more than max_cost the search stops and returns
    None, exactly as if target were unreachable — any path to it would
    cost at least that much. A caller that would reject any result dearer
    than some threshold anyway (map_match's stitch outlier guard) passes
    that threshold so an unreachable or far-off target doesn't settle the
    whole graph before answering. The default is unbounded.

    `path` is the node sequence from source to target, each paired with the
    cumulative route distance in meters at that node (source -> 0.0, target
    -> distance_m). It comes from a predecessor table written in lockstep
    with dist_to, so a node's recorded along-distance is always the distance
    along the very chain the predecessor table describes — see
    places_along_route, the caller that needs it. route() shares this same
    search through _shortest_path and reads the path only when its caller
    asked for geometry (include_path — see _path_linestring); otherwise it
    uses just the two costs.
    """
    if source == target:
        return 0.0, 0.0, [(source, 0.0)]
    if native.AVAILABLE:
        routed = _native_dijkstra(graph, source, target, speed_m_s, max_cost)
        if routed is not _NATIVE_UNAVAILABLE:
            return routed
    time_to: dict[str, float] = {source: 0.0}
    dist_to: dict[str, float] = {source: 0.0}
    prev: dict[str, str] = {}
    heap = [(0.0, source)]
    while heap:
        t, node = heapq.heappop(heap)
        if t > time_to.get(node, math.inf):
            continue
        if t > max_cost:
            return None
        if node == target:
            path: list[tuple[str, float]] = []
            cur = node
            while True:
                path.append((cur, dist_to[cur]))
                if cur == source:
                    break
                cur = prev[cur]
            path.reverse()
            return t, dist_to[node], path
        for neighbor, weight, length_m in graph.adjacency[node]:
            nt = t + weight / speed_m_s
            if nt < time_to.get(neighbor, math.inf):
                time_to[neighbor] = nt
                dist_to[neighbor] = dist_to[node] + length_m
                prev[neighbor] = node
                heapq.heappush(heap, (nt, neighbor))
    return None


def _node_elevations_for_flat(graph: Graph) -> tuple[dict[str, float], str | None]:
    """(node_id -> elevation_m, hard-failure detail) for prefer="flat" on `graph`.

    Fetches Copernicus GLO-30 elevations for up to FLAT_MAX_ELEVATION_NODES
    of the graph's nodes (a deterministic, evenly-spaced subset — via
    _sample_evenly over the sorted node ids — when there are more than
    that), via elevation.elevations_at in chunks of its own
    MAX_BATCH_POINTS. A node with no DEM coverage (ocean, excluded tile) or
    outside the sampled subset simply has no entry in the returned dict —
    _dijkstra_path_to_target_flat treats an edge touching such a node as
    unpenalized (plain distance), never a fabricated elevation.

    The result is cached as a plain attribute on `graph` itself (not part
    of the Graph class, and never persisted to the on-disk graph pickle —
    _persist_graph_to_disk runs before any caller ever reaches this
    function), so a graph reused across several prefer="flat" route() calls
    in the same process pays for the elevation fetch once.

    The second return value is None on ordinary success (including partial
    DEM coverage — that's not a failure, just fewer penalized edges); it is
    an error detail string only when the elevation service itself could not
    be reached at all (network/format failure on the very first chunk),
    which route() surfaces as a note rather than failing the whole request.
    """
    cached = getattr(graph, "_flat_node_elev", None)
    if cached is not None:
        return cached, getattr(graph, "_flat_node_elev_error", None)

    node_ids = _sample_evenly(sorted(graph.coords), FLAT_MAX_ELEVATION_NODES)
    points = [graph.coords[node_id] for node_id in node_ids]
    node_elev: dict[str, float] = {}
    error: str | None = None
    for i in range(0, len(points), elevation.MAX_BATCH_POINTS):
        chunk_ids = node_ids[i : i + elevation.MAX_BATCH_POINTS]
        chunk_points = points[i : i + elevation.MAX_BATCH_POINTS]
        try:
            results = elevation.elevations_at(chunk_points)
        except (errors.UpstreamUnavailable, elevation.ElevationFormatError) as e:
            error = str(e)
            break
        for node_id, r in zip(chunk_ids, results):
            value = r.get("elevation_m")
            if value is not None:
                node_elev[node_id] = value

    graph._flat_node_elev = node_elev
    graph._flat_node_elev_error = error
    return node_elev, error


def _dijkstra_path_to_target_flat(
    graph: Graph,
    source: str,
    target: str,
    speed_m_s: float,
    node_elev: dict[str, float],
    climb_penalty_m_per_m: float = FLAT_CLIMB_PENALTY_M_PER_M,
) -> tuple[float, float, list[tuple[str, float]]] | None:
    """Like _dijkstra_path_to_target, but ranks edges by (length_m +
    climb penalty) / speed instead of plain length_m / speed, so the search
    trades distance for climb — see FLAT_CLIMB_PENALTY_M_PER_M.

    The climb penalty applies only in the uphill direction of travel (a
    descent costs nothing extra — prefer="flat" is about avoiding climbs,
    not avoiding grade in general) and only when both endpoints of an edge
    have a known elevation in `node_elev`; an edge touching an unannotated
    node (outside FLAT_MAX_ELEVATION_NODES's sample, or no DEM coverage) is
    ranked by plain distance, same as _dijkstra_path_to_target.

    Three accumulators travel together per node, mirroring
    _dijkstra_path_to_target's time/distance pair: `rank` (penalized —
    used only to order the heap and decide what's "shortest"), `time`, and
    `dist` (both true/unpenalized). The returned duration_s/distance_m are
    the *true* costs of whatever path minimizes rank, never the penalized
    numbers — a flat-preferring route still reports its real distance and
    time, not an inflated one.
    """
    if source == target:
        return 0.0, 0.0, [(source, 0.0)]
    rank_to: dict[str, float] = {source: 0.0}
    time_to: dict[str, float] = {source: 0.0}
    dist_to: dict[str, float] = {source: 0.0}
    prev: dict[str, str] = {}
    heap = [(0.0, source)]
    while heap:
        r, node = heapq.heappop(heap)
        if r > rank_to.get(node, math.inf):
            continue
        if node == target:
            path: list[tuple[str, float]] = []
            cur = node
            while True:
                path.append((cur, dist_to[cur]))
                if cur == source:
                    break
                cur = prev[cur]
            path.reverse()
            return time_to[node], dist_to[node], path
        elev_a = node_elev.get(node)
        for neighbor, weight, length_m in graph.adjacency[node]:
            climb_m = 0.0
            if elev_a is not None:
                elev_b = node_elev.get(neighbor)
                if elev_b is not None:
                    climb_m = max(0.0, elev_b - elev_a)
            nr = r + (weight + climb_penalty_m_per_m * climb_m) / speed_m_s
            if nr < rank_to.get(neighbor, math.inf):
                rank_to[neighbor] = nr
                time_to[neighbor] = time_to[node] + weight / speed_m_s
                dist_to[neighbor] = dist_to[node] + length_m
                prev[neighbor] = node
                heapq.heappush(heap, (nr, neighbor))
    return None


# Decimal places kept on emitted path coordinates. 6 dp is ~0.11 m at the
# equator — finer than any snapping or graph-node precision the router has —
# and rounding *before* the simplify pass matters: simplify_geometry's
# token-fit search measures the very coordinates that get returned, so
# rounding afterwards would invalidate its budget accounting.
PATH_COORD_PRECISION = 6

# Reserve for the fields that ride alongside "path" in the response
# ("path_max_deviation_m" and its number). Small and fixed; kept explicit so
# the path's own token cap can't eat the envelope it needs.
PATH_ENVELOPE_TOKENS = 12

# Below this many tokens there is no honest path to return: even a bare
# two-point LineString costs roughly this much. If the remaining budget is
# smaller, the path is dropped with a note rather than emitted truncated.
PATH_MIN_TOKENS = 30

# Said instead of a path when one couldn't be fitted. Priced against the
# budget before it's attached (see route) — at very small budgets even this
# doesn't fit, and the bare "path_omitted" flag is all that's left. Kept
# terse for exactly that reason: a note that costs more than the path it is
# apologizing for can only ever be dropped.
PATH_OMITTED_NOTE = "omitted (not truncated) to fit the token budget; raise PLACEROOT_TOKEN_BUDGET"


def _path_linestring(
    graph: Graph, path: list[tuple[str, float]], max_tokens: int
) -> tuple[dict, float] | None:
    """(GeoJSON LineString, deviation_m from the source roads), or None if it can't fit max_tokens.

    `path` is _dijkstra_path_to_target's node sequence (source first, target
    last), so the emitted coordinates are already in A->B order; each node
    is read out of Graph.coords and flipped to GeoJSON's [lon, lat], with
    the traversed edge's own shape vertices (Graph.shape_between) spliced
    in between consecutive nodes so the line follows the road instead of
    cutting the chord across each curve. Without them the emitted line can
    be dramatically shorter than the distance_m reported alongside it, while
    a deviation of 0.0 claims it is exact.

    Simplification goes through the same simplify.simplify_geometry the
    isochrone polygon and building footprints use — a token budget, not a
    tolerance in degrees. RDP always keeps the first and last index, so the
    simplified line still starts at A's snapped node and ends at B's; the
    two assignments below re-pin them anyway so that guarantee is stated in
    code rather than inherited by assumption.

    Returns None when even the fully simplified line doesn't fit max_tokens
    (simplify_geometry returns its most-simplified best effort rather than
    failing, so the fit is re-checked here). Callers drop the path and say
    so — coordinates are never silently truncated, which would hand back a
    line that stops short of the destination while looking complete.
    """
    coords: list[list[float]] = []

    def push(lon: float, lat: float) -> None:
        point = [round(lon, PATH_COORD_PRECISION), round(lat, PATH_COORD_PRECISION)]
        # A shape vertex can round onto the node it sits next to; a repeated
        # position adds tokens and tells the reader nothing.
        if not coords or coords[-1] != point:
            coords.append(point)

    prev_node: str | None = None
    shape_dropped_m = 0.0
    for node_id, _along_m in path:
        latlon = graph.coords.get(node_id)
        if latlon is None:  # pragma: no cover - every path node came from the graph
            continue
        if prev_node is not None:
            shape, dropped_m = graph.shape_between(prev_node, node_id)
            shape_dropped_m = max(shape_dropped_m, dropped_m)
            for shape_lon, shape_lat in shape:
                push(shape_lon, shape_lat)
        lat, lon = latlon
        push(lon, lat)
        prev_node = node_id
    if not coords:
        return None
    if len(coords) == 1:
        # source == target (both endpoints snapped to the same node): a
        # one-position LineString isn't valid GeoJSON, so emit the
        # zero-length two-position line, which is.
        coords.append(list(coords[0]))

    simplified = simplify.simplify_geometry(
        {"type": "LineString", "coordinates": coords}, max_tokens=max_tokens
    )
    geometry = simplified["geometry"]
    line = geometry["coordinates"]
    line[0], line[-1] = coords[0], coords[-1]
    if budget.estimate_tokens({"path": geometry}) > max_tokens:
        return None
    # Two things move the emitted line off the source geometry, and they
    # COMPOSE rather than compete: build_graph's GRAPH_SHAPE_EPSILON_M pruning
    # displaced the retained vertices from the source roads by up to
    # shape_dropped_m, and the token-fit simplification here displaced the
    # emitted line from those already-pruned vertices by up to
    # max_deviation_m. A vertex can be pruned 2m one way and then simplified
    # 40m further the same way, so the true bound is the sum; reporting the
    # larger of the two understates it (and reporting only the second is how
    # a perfectly-fitting curvy route came back claiming 0.0). The sum is a
    # bound, not a measurement — the two displacements can also partly cancel
    # — which is what "max_deviation" claims.
    return geometry, simplified["max_deviation_m"] + shape_dropped_m


def _interp_along_node_path(
    graph: Graph, path: list[tuple[str, float]], target_m: float
) -> tuple[float, float]:
    """(lat, lon) at along-route distance `target_m`, interpolated along the
    straight chords between `path`'s node coordinates.

    This is a coarser approximation than _path_linestring's polyline — it
    ignores each traversed edge's own shape vertices and just walks the
    graph nodes — adequate for an elevation profile's sample points, which
    don't need to trace the road's every curve.
    """
    if target_m <= path[0][1]:
        return graph.coords[path[0][0]]
    if target_m >= path[-1][1]:
        return graph.coords[path[-1][0]]
    i = 0
    while i < len(path) - 2 and path[i + 1][1] < target_m:
        i += 1
    id_a, m_a = path[i]
    id_b, m_b = path[i + 1]
    lat_a, lon_a = graph.coords[id_a]
    lat_b, lon_b = graph.coords[id_b]
    span_m = m_b - m_a
    frac = (target_m - m_a) / span_m if span_m > 0 else 0.0
    return lat_a + frac * (lat_b - lat_a), lon_a + frac * (lon_b - lon_a)


def _route_elevation_profile(
    graph: Graph, path: list[tuple[str, float]], distance_m: float, max_tokens: int
) -> dict | None:
    """Elevation profile for a computed route (#313), or None if it can't fit max_tokens.

    Samples up to ELEVATION_PROFILE_MAX_SAMPLES evenly-spaced points along
    the route's node path (straight chords between nodes, via
    _interp_along_node_path — not the traversed segments' own curved shape,
    a coarser approximation than route(include_path=True)'s polyline but
    adequate for a climb profile) and looks each one up through
    elevation.elevations_at in a single batch call (the sample cap sits
    under elevation.MAX_BATCH_POINTS), so the extra cost is bounded
    independent of the route's length.

    Returns a dict with "total_climb_m"/"total_descent_m"/"max_grade_pct" —
    computed only over consecutive sample pairs that both had known
    elevation, never faked as 0.0 for an unsampled stretch — plus "samples"
    (an [at_m, elevation_m] list, elevation_m null where the DEM had no
    coverage at that point), thinned further if needed to fit max_tokens,
    and dropped (with "samples_omitted": true) if even the shortest version
    doesn't fit. A "note" is added whenever coverage was partial (naming how
    many of the sampled points were uncovered) or entirely absent (in which
    case the climb/descent/grade keys are omitted rather than reported as
    0.0), or whenever the elevation service itself couldn't be reached
    (network/format failure), in which case only "note" is returned.

    Returns None (route() then drops the profile with "elevation_omitted":
    true) if max_tokens is too small to hold even the note-only form, or if
    the route has no length to profile (path has under 2 nodes).
    """
    if max_tokens < ELEVATION_MIN_TOKENS or len(path) < 2 or distance_m <= 0:
        return None

    n = min(ELEVATION_PROFILE_MAX_SAMPLES, max(ELEVATION_PROFILE_MIN_SAMPLES, len(path)))
    targets_m = [i / (n - 1) * distance_m for i in range(n)]
    points = [_interp_along_node_path(graph, path, t) for t in targets_m]

    elevations: list[float | None] = []
    try:
        for i in range(0, len(points), elevation.MAX_BATCH_POINTS):
            chunk = points[i : i + elevation.MAX_BATCH_POINTS]
            elevations.extend(r.get("elevation_m") for r in elevation.elevations_at(chunk))
    except (errors.UpstreamUnavailable, elevation.ElevationFormatError) as e:
        profile = {"note": f"elevation service unavailable: {e}"}
        return profile if budget.estimate_tokens({"elevation": profile}) <= max_tokens else None

    covered = sum(1 for e in elevations if e is not None)
    profile: dict = {}
    if covered == 0:
        profile["note"] = f"{elevation._NO_COVERAGE_NOTE}; climb/descent/grade cannot be computed"
    else:
        total_climb_m = 0.0
        total_descent_m = 0.0
        max_grade_pct = 0.0
        for i in range(n - 1):
            e_a, e_b = elevations[i], elevations[i + 1]
            if e_a is None or e_b is None:
                continue
            delta_m = e_b - e_a
            if delta_m > 0:
                total_climb_m += delta_m
            else:
                total_descent_m += -delta_m
            seg_m = targets_m[i + 1] - targets_m[i]
            if seg_m > 0:
                max_grade_pct = max(max_grade_pct, abs(delta_m) / seg_m * 100.0)
        profile["total_climb_m"] = round(total_climb_m, 1)
        profile["total_descent_m"] = round(total_descent_m, 1)
        profile["max_grade_pct"] = round(max_grade_pct, 1)
        if covered < n:
            profile["note"] = (
                f"elevation coverage missing for {n - covered}/{n} sampled points; "
                "climb/descent/grade reflect only the covered stretches"
            )

    samples = [
        [round(t, 1), (round(e, 1) if e is not None else None)]
        for t, e in zip(targets_m, elevations)
    ]
    profile["samples"] = samples
    if budget.estimate_tokens({"elevation": profile}) <= max_tokens:
        return profile

    # Thin the samples array to fit; the stats above are cheap and already
    # final, so only the raw sample list shrinks.
    for keep_n in (20, 10, 5, ELEVATION_PROFILE_MIN_SAMPLES):
        if keep_n >= len(samples):
            continue
        profile["samples"] = _sample_evenly(samples, keep_n)
        if budget.estimate_tokens({"elevation": profile}) <= max_tokens:
            return profile

    # Even the shortest sample list doesn't fit: drop it, keep the stats.
    del profile["samples"]
    profile["samples_omitted"] = True
    return profile if budget.estimate_tokens({"elevation": profile}) <= max_tokens else None


def route(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    mode: str = "drive",
    include_path: bool = False,
    include_elevation: bool = False,
    prefer: str | None = None,
    avoid: object = None,
) -> dict:
    """Shortest-path distance + duration between two points, by mode; geometry on request (#161).

    Extracts a bounded street graph around the midpoint of the two points
    (radius derived from their straight-line distance, same RADIUS_BUFFER
    padding as isochrone's own extraction; cached across calls via
    _get_or_build_graph (#39), shared with isochrone) and runs a target-terminated
    Dijkstra from the origin's snapped node to the destination's, tracking
    both cumulative time and cumulative true edge length (Graph.adjacency's
    length_m, distinct from a drive graph's baked-seconds weight — see
    Graph's docstring) so distance_m is exact even for drive mode.

    Raises UnsupportedMode for an unknown mode string, ValueError if any
    coordinate isn't a finite number, and RouteTooLong if the two points'
    straight-line distance exceeds ROUTE_MAX_STRAIGHT_LINE_M[mode] (real
    road distance is always >= straight-line, so this is a conservative
    reject before any graph extraction is attempted). ROUTE_MAX_STRAIGHT_LINE_M
    is derived per-mode from MODE_CONFIG[mode]["max_radius_m"] (the same cap
    isochrone's graph extraction enforces) via straight_line_max = 2 *
    (max_radius_m - SNAP_RADIUS_M) / RADIUS_BUFFER, so it's always the true,
    enforced limit rather than an independently-chosen number that could be
    looser than what extraction actually allows. Raises
    NoGraphNearby if no radius (including the widened retry —
    ROUTE_RADIUS_RETRY_FACTOR) ever produces a usable graph with both
    points snapped. A non-final radius never raises on its own — an empty
    graph or a failed snap at that radius just moves on to the next, larger
    radius rather than giving up early; only the outcome of the *last*
    radius tried decides between NoGraphNearby and returning {"error":
    "no_route"}. If both points snap at some radius but no path connects
    them, the extraction radius is widened once and retried; once both
    points have snapped successfully at any radius, a later radius's snap
    failure or empty graph no longer raises NoGraphNearby — it falls
    through to the structured {"error": "no_route"} result instead, since
    both points are known to be on real street graphs and simply
    disconnected, which is the accurate answer.

    avoid (#425) is a list of road classes to keep the route off —
    AVOIDABLE_CLASSES, i.e. "motorway" and/or "trunk", each also removing
    its _link ramps. Raises ValueError naming the supported values for
    anything else. It filters the extracted graph (see build_graph), so an
    avoiding route builds and caches its own graph rather than reusing the
    plain one. On walk and cycle it is a documented no-op (both modes
    already exclude those classes), echoed back with an "avoid_note" rather
    than rejected. If the avoid set disconnects the two ends, the ordinary
    no_route result comes back with its "try" naming avoid as the likely
    cause. There is no avoid for tolls or ferries: see AVOIDABLE_CLASSES
    for why the open data cannot support either honestly.

    On success returns {"distance_m", "duration_s", "mode", "from", "to"},
    plus "truncated"/"note" if the extraction graph hit MAX_GRAPH_SEGMENTS,
    and "avoid" echoing the classes when one was given.

    include_path=True additionally returns "path", a GeoJSON LineString
    tracing the route from A's snapped node to B's — following each
    traversed segment's own shape vertices, not chords between
    intersections — and "path_max_deviation_m", a bound on how far the
    emitted line strays from the source road geometry: the build-time shape
    pruning and the token-fit simplification displace it in turn, so the two
    are summed (0.0 only when neither dropped anything). It is omitted entirely
    by default — compact-first: most callers want the distance and duration,
    and the polyline is by far the largest thing this tool can return. The
    line is fitted to whatever of the token budget the rest of the response
    leaves (see _path_linestring); if even a fully simplified line doesn't
    fit, the response carries "path_omitted": true and a "path_note" instead
    of a path that stops short of the destination.

    For walk/cycle (constant speed per mode), distance_m and duration_s
    always satisfy distance_m == duration_s * mode_speed_m_s exactly (both
    are derived from the same edges along the same min-time path); for
    drive, duration_s comes from baked per-edge time weights while
    distance_m is summed length_m independently, so no such identity holds.

    prefer="flat" (#313) reweights the search to trade distance for climb —
    see _dijkstra_path_to_target_flat and FLAT_CLIMB_PENALTY_M_PER_M — using
    per-node elevations fetched for the extracted subgraph (bounded to
    FLAT_MAX_ELEVATION_NODES lookups; see _node_elevations_for_flat). Only
    supported for mode="walk"/"cycle" (drive raises ValueError with
    prefer="flat"; grade doesn't change a drive's comfort the way it does on
    foot or a bike). If the elevation service can't be reached, or has no
    DEM coverage at all in the extraction area, the result falls back to a
    plain-distance route and carries "prefer_note" explaining why — it never
    silently claims a flat preference it didn't apply. When honored, the
    result still reports the path's *true* distance_m/duration_s, not a
    penalized number.

    IMPORTANT — what prefer="flat" does NOT guarantee: it minimizes
    elevation *grade*, nothing else. Overture's transportation schema, as
    read by this router (class, connectors, speed_limits,
    access_restrictions — see build_graph), carries no step-count,
    kerb-ramp, or surface attributes, so a class="steps" segment is
    classified exactly like any other footway and can still appear on a
    "flat" route if it happens to be short and roughly level in elevation.
    This is not a step-free, stroller-, or wheelchair-accessible mode —
    only a real accessibility dataset could support that claim honestly,
    and this one doesn't have it.

    include_elevation=True (#313) additionally returns "elevation", a
    compact climb profile from elevation.py's Copernicus GLO-30 reader —
    see _route_elevation_profile for its total_climb_m/total_descent_m/
    max_grade_pct/samples fields and how missing DEM coverage is reported
    honestly (never a fake 0.0). Off by default, fitted to whatever of the
    token budget the rest of the response leaves; if even the note-only
    form doesn't fit, the response carries "elevation_omitted": true.
    """
    if prefer is not None and prefer not in SUPPORTED_PREFERENCES:
        raise ValueError(
            f"unsupported prefer={prefer!r}; supported: {sorted(SUPPORTED_PREFERENCES)}"
        )
    if prefer == PREFER_FLAT and mode not in FLAT_PREFERENCE_MODES:
        raise ValueError(
            f"prefer='flat' is only supported for mode in {sorted(FLAT_PREFERENCE_MODES)}, "
            f"got mode={mode!r}"
        )
    avoid_classes = normalize_avoid(avoid)
    if not include_elevation and prefer is None:
        if mode not in MODE_CONFIG:
            raise UnsupportedMode(mode)
        for value in (from_lat, from_lon, to_lat, to_lon):
            if not _is_finite_number(value):
                raise ValueError("from_lat/from_lon/to_lat/to_lon must be finite numbers")
        config = MODE_CONFIG[mode]
        max_radius_m = config["max_radius_m"]
        cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
        straight_line_m = _haversine_m(from_lat, from_lon, to_lat, to_lon)
        if straight_line_m > cap_m:
            raise RouteTooLong(straight_line_m, cap_m)
        base_radius_m = max(
            straight_line_m / 2.0 * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M
        )
        if base_radius_m > max_radius_m:
            raise RouteTooLong(straight_line_m, cap_m)
        from placeroot import pmtiles

        bake_time = mode == "drive"
        const_speed = config["default_speed_m_s"]
        dijkstra_speed = 1.0 if bake_time else const_speed
        pm_res = pmtiles.route(
            from_lat,
            from_lon,
            to_lat,
            to_lon,
            base_radius_m,
            sorted(_excluded_classes_for(mode, avoid_classes)),
            mode,
            config["respects_oneway"],
            bake_time,
            dijkstra_speed,
            max_tiles=400,
            want_path=include_path,
            want_shapes=include_path,
        )
        if pm_res is not None:
            duration_s, distance_m, pm_pts = pm_res
            if duration_s < 0.0:
                return _no_route_result(
                    from_lat, from_lon, to_lat, to_lon, mode, avoid=avoid_classes
                )
            result = {
                "distance_m": round(distance_m, 1),
                "duration_s": round(duration_s, 1),
                "mode": mode,
                "from": {"lat": from_lat, "lon": from_lon},
                "to": {"lat": to_lat, "lon": to_lon},
            }
            if avoid_classes:
                result["avoid"] = list(avoid_classes)
                if not _graph_cache_avoid_tag(mode, avoid_classes):
                    result["avoid_note"] = (
                        f"mode {mode!r} already excludes {list(avoid_classes)}; "
                        "the route is unchanged by avoid"
                    )
            if include_path:
                max_tokens = budget.token_budget()
                base_tokens = budget.estimate_tokens(result)
                path_tokens = max_tokens - base_tokens - PATH_ENVELOPE_TOKENS
                line = None
                if path_tokens >= PATH_MIN_TOKENS and pm_pts:
                    coords: list[list[float]] = []
                    for pt_lat, pt_lon, _along in pm_pts:
                        p = [
                            round(pt_lon, PATH_COORD_PRECISION),
                            round(pt_lat, PATH_COORD_PRECISION),
                        ]
                        if not coords or coords[-1] != p:
                            coords.append(p)
                    if len(coords) == 1:
                        coords.append(list(coords[0]))
                    if coords:
                        simplified = simplify.simplify_geometry(
                            {"type": "LineString", "coordinates": coords},
                            max_tokens=path_tokens,
                        )
                        geometry = simplified["geometry"]
                        g_coords = geometry["coordinates"]
                        g_coords[0], g_coords[-1] = coords[0], coords[-1]
                        if budget.estimate_tokens({"path": geometry}) <= path_tokens:
                            line = (geometry, simplified["max_deviation_m"])
                if line is None:
                    explained = {**result, "path_omitted": True, "path_note": PATH_OMITTED_NOTE}
                    flagged = {**result, "path_omitted": True}
                    if budget.estimate_tokens(explained) <= max_tokens:
                        result = explained
                    elif budget.estimate_tokens(flagged) <= max_tokens:
                        result = flagged
                else:
                    geometry, deviation_m = line
                    result["path"] = geometry
                    result["path_max_deviation_m"] = round(deviation_m, 2)
            return result

    graph, found, meta = _shortest_path(
        from_lat,
        from_lon,
        to_lat,
        to_lon,
        mode,
        want_shapes=include_path,
        prefer=prefer,
        avoid=avoid_classes,
    )
    if found is None:
        return _no_route_result(from_lat, from_lon, to_lat, to_lon, mode, avoid=avoid_classes)

    duration_s, distance_m, path = found
    result = {
        "distance_m": round(distance_m, 1),
        "duration_s": round(duration_s, 1),
        "mode": mode,
        "from": {"lat": from_lat, "lon": from_lon},
        "to": {"lat": to_lat, "lon": to_lon},
    }
    if prefer is not None:
        result["prefer"] = prefer
    if avoid_classes:
        result["avoid"] = list(avoid_classes)
        if not _graph_cache_avoid_tag(mode, avoid_classes):
            result["avoid_note"] = (
                f"mode {mode!r} already excludes {list(avoid_classes)}; "
                "the route is unchanged by avoid"
            )
    if meta.get("prefer_flat_note"):
        result["prefer_note"] = meta["prefer_flat_note"]
    if graph.truncated:
        result["truncated"] = True
        result["note"] = (
            "the street graph hit its size cap; this route may be suboptimal or incomplete"
        )
    if include_path:
        # Whatever the rest of the response (including any truncation note)
        # leaves of the budget is what the polyline gets, so adding the path
        # can never push the answer over the budget the other tools respect.
        max_tokens = budget.token_budget()
        base_tokens = budget.estimate_tokens(result)
        path_tokens = max_tokens - base_tokens - PATH_ENVELOPE_TOKENS
        line = (
            _path_linestring(graph, path, path_tokens) if path_tokens >= PATH_MIN_TOKENS else None
        )
        if line is None:
            # The "why there's no path" explanation is itself ~35 tokens, so
            # it has to be priced inside the fit decision rather than stapled
            # on after it — a budget too small to hold the path is often too
            # small to hold a paragraph about the path either (#161 sweep:
            # budget=60 produced a 78-token response). Fall back to the bare
            # flag, then to saying nothing, so the answer never overruns.
            explained = {**result, "path_omitted": True, "path_note": PATH_OMITTED_NOTE}
            flagged = {**result, "path_omitted": True}
            if budget.estimate_tokens(explained) <= max_tokens:
                result = explained
            elif budget.estimate_tokens(flagged) <= max_tokens:
                result = flagged
        else:
            geometry, deviation_m = line
            result["path"] = geometry
            result["path_max_deviation_m"] = round(deviation_m, 2)
    if include_elevation:
        # Same budget-fitting shape as include_path above: whatever the rest
        # of the response (path included, if both were requested) leaves is
        # what the elevation profile gets.
        max_tokens = budget.token_budget()
        base_tokens = budget.estimate_tokens(result)
        elevation_tokens = max_tokens - base_tokens - ELEVATION_ENVELOPE_TOKENS
        profile = (
            _route_elevation_profile(graph, path, distance_m, elevation_tokens)
            if elevation_tokens >= ELEVATION_MIN_TOKENS
            else None
        )
        if profile is None:
            candidate = {**result, "elevation_omitted": True}
            if budget.estimate_tokens(candidate) <= max_tokens:
                result = candidate
        else:
            result["elevation"] = profile
    return result


# Roadmap §4, next tier: no_route names the next move rather than leaving
# the caller to re-guess. Tuned per mode since the honest next step differs
# — walk/cycle reach footpaths, ferries-adjacent islands, and pedestrian-
# only bridges that drive cannot, so a drive dead end is more often a real
# gap than a walk one; no mode here invents a capability this server
# doesn't have (no transit, no ferry routing).
_NO_ROUTE_TRY = {
    "drive": (
        "check the points are on the same landmass/road network; "
        "walk or cycle mode reaches footpaths and pedestrian bridges drive cannot"
    ),
    "cycle": (
        "check the points are on the same landmass/road network; "
        "walk mode reaches footpaths and stairs cycle cannot"
    ),
    "walk": "check the points are on the same landmass and connected by mapped path or road",
}


def _no_route_result(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    mode: str,
    avoid: Iterable[str] = (),
) -> dict:
    """The structured "both points snapped, nothing connects them" answer,
    shared by route() and places_along_route(). Carries "try" naming the
    next move, tuned per mode (roadmap §4).

    When the call carried an avoid set (#425), that is named first as the
    likely cause: removing motorways can genuinely cut a pair apart (a
    bridge or bypass may be the only link), and "drop avoid and retry" is
    a next move the caller can act on immediately, unlike "check the two
    points are on the same landmass"."""
    avoid_classes = tuple(avoid)
    hint = _NO_ROUTE_TRY.get(mode, _NO_ROUTE_TRY["walk"])
    if avoid_classes:
        hint = (
            f"avoid={list(avoid_classes)} removed those road classes from the graph and "
            f"may be what disconnects the two ends — retry without avoid; failing that, {hint}"
        )
    result = {
        "error": "no_route",
        "detail": "no path found between the points in the searched area",
        "mode": mode,
        "from": {"lat": from_lat, "lon": from_lon},
        "to": {"lat": to_lat, "lon": to_lon},
        "try": hint,
    }
    if avoid_classes:
        result["avoid"] = list(avoid_classes)
    return result


def _shortest_path(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    mode: str,
    want_shapes: bool = False,
    prefer: str | None = None,
    avoid: Iterable[str] = (),
) -> tuple[Graph, tuple[float, float, list[tuple[str, float]]] | None, dict]:
    """(graph, (duration_s, distance_m, path), meta) for the A->B min-time path.

    want_shapes asks the extraction for per-edge shape vertices; only
    route(include_path=True) needs them (_path_linestring). places_along_route
    reads the node sequence and nothing else, so it leaves them off and gets
    the cheaper graph.

    The shared machinery behind route() and places_along_route(): input
    validation, the straight-line/radius caps, the widen-and-retry
    extraction loop, endpoint snapping, and the path search itself. The
    second element is None when both endpoints snapped into a graph but no
    path connects them — callers turn that into their own structured
    no_route answer (_no_route_result). Every error case (UnsupportedMode,
    ValueError, RouteTooLong, NoGraphNearby) raises exactly as route()'s
    docstring describes.

    prefer="flat" (#313, route()-only — places_along_route never passes it)
    switches the path search to _dijkstra_path_to_target_flat, ranking edges
    by distance plus a climb penalty instead of plain distance. `meta` is {}
    unless prefer="flat" degraded to plain-distance routing (no DEM coverage
    in the extraction area, or the elevation service couldn't be reached),
    in which case it carries "prefer_flat_note" explaining why — route()
    surfaces that as "prefer_note" rather than silently ignoring the ask.
    avoid (#425) is an already-validated class tuple (normalize_avoid) that
    is forwarded to the extraction: the search itself is unchanged, the
    graph it searches is simply missing those classes' edges. It selects a
    different cache slot, so an avoiding route over a warm plain area still
    pays one cold build.

    Validating that mode supports prefer="flat" is the caller's job (route()
    does it before calling here); this function assumes it's already valid.
    """
    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    for value in (from_lat, from_lon, to_lat, to_lon):
        if not _is_finite_number(value):
            raise ValueError("from_lat/from_lon/to_lat/to_lon must be finite numbers")

    config = MODE_CONFIG[mode]
    max_radius_m = config["max_radius_m"]
    const_speed = config["default_speed_m_s"]  # None => drive's per-edge/baked-time model

    cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
    straight_line_m = _haversine_m(from_lat, from_lon, to_lat, to_lon)
    if straight_line_m > cap_m:
        raise RouteTooLong(straight_line_m, cap_m)

    center_lat, center_lon = _midpoint(from_lat, from_lon, to_lat, to_lon)
    base_radius_m = max(straight_line_m / 2.0 * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M)
    if base_radius_m > max_radius_m:
        # ROUTE_MAX_STRAIGHT_LINE_M is derived directly from max_radius_m
        # (see its definition above), so this should essentially never fire
        # — it's a redundant safety net against floating-point edge cases
        # only. Reports the same (already-correct) cap_m so the number in
        # the error always matches the true, enforced limit.
        raise RouteTooLong(straight_line_m, cap_m)

    radii_m = [base_radius_m]
    retry_radius_m = min(base_radius_m * ROUTE_RADIUS_RETRY_FACTOR, max_radius_m)
    if retry_radius_m > base_radius_m:
        radii_m.append(retry_radius_m)

    # A non-final radius never raises here — it only records why this
    # attempt didn't work and continues to the next (larger) radius. Only
    # once every radius has been tried do we decide the failure kind:
    # NoGraphNearby if the points (or the area) never produced a usable
    # graph with both endpoints snapped, or a structured no_route result if
    # they did snap at some radius but no path connected them (snapped_both
    # — Bug 4: a *later*, larger-radius snap failure must not override an
    # earlier successful snapped_both and raise NoGraphNearby instead of
    # falling through to no_route).
    found = None
    graph = None
    meta: dict = {}
    snapped_both = False
    for i, radius_m in enumerate(radii_m):
        is_last = i == len(radii_m) - 1
        # Via the shared graph cache (#39), not a bare build_graph: repeat
        # routes over the same area — and route()/isochrone() over the same
        # area — reuse one extraction instead of paying a fresh multi-second
        # upstream scan each call.
        graph = _get_or_build_graph(
            center_lat,
            center_lon,
            radius_m,
            mode,
            speed_m_s=None,
            want_shapes=want_shapes,
            avoid=avoid,
            pad=i == 0,  # the retry is already widened; see ROUTE_RADIUS_RETRY_FACTOR
        )
        if graph.node_count() == 0:
            if is_last and not snapped_both:
                raise NoGraphNearby(center_lat, center_lon, radius_m, mode=mode)
            continue

        source = snap_to_graph(graph, from_lat, from_lon)
        if source is None:
            if is_last and not snapped_both:
                raise NoGraphNearby(from_lat, from_lon, radius_m, mode=mode)
            continue
        target = snap_to_graph(graph, to_lat, to_lon)
        if target is None:
            if is_last and not snapped_both:
                raise NoGraphNearby(to_lat, to_lon, radius_m, mode=mode)
            continue

        snapped_both = True
        speed = 1.0 if graph.weight_is_time else const_speed
        if prefer == PREFER_FLAT:
            node_elev, elev_error = _node_elevations_for_flat(graph)
            if elev_error is not None:
                meta.setdefault(
                    "prefer_flat_note",
                    f"could not honor prefer='flat' ({elev_error}); "
                    "routed by plain distance instead",
                )
                found = _dijkstra_path_to_target(graph, source, target, speed)
            elif not node_elev:
                meta.setdefault(
                    "prefer_flat_note",
                    "no Copernicus GLO-30 elevation coverage in this area; "
                    "routed by plain distance instead",
                )
                found = _dijkstra_path_to_target(graph, source, target, speed)
            else:
                found = _dijkstra_path_to_target_flat(graph, source, target, speed, node_elev)
        else:
            found = _dijkstra_path_to_target(graph, source, target, speed)
        if found is not None:
            break

    # found is None here only with snapped_both True: the loop above raises
    # NoGraphNearby before falling through on the last radius whenever
    # snapped_both is still False, so reaching that point with found still
    # None means both endpoints snapped at some radius (Bug 4: even if a
    # *later*, larger retry radius then failed to snap, that later failure
    # just `continue`s rather than raising and clobbering this — the
    # accurate answer is no_route, not NoGraphNearby).
    return graph, found, meta


def _sample_evenly(items: list, count: int) -> list:
    """At most `count` items spread evenly across `items`, keeping order and both ends.

    Same idea as decimate() but index-based over a plain sequence. When
    `items` is longer than `count` the step is > 1, so the rounded indices
    strictly increase and exactly `count` items come back — no dedup gap.
    """
    if count <= 0:
        return []
    if len(items) <= count:
        return list(items)
    if count == 1:
        return [items[0]]
    step = (len(items) - 1) / (count - 1)
    return [items[round(i * step)] for i in range(count)]


def _subsample_path(path: list[tuple[str, float]], max_nodes: int) -> list[tuple[str, float]]:
    """Evenly thin a node path to at most max_nodes entries, keeping both ends.

    The last node is pinned (via _sample_evenly) since the corridor's
    along_m readings should still reach the route's full length after
    thinning. max_nodes < 2 is meaningless for a path — a corridor needs at
    least the two endpoints — so it leaves the path alone.
    """
    if max_nodes < 2:
        return path
    return _sample_evenly(path, max_nodes)


def _corridor_bbox(
    coords: list[tuple[float, float]], buffer_m: float
) -> tuple[float, float, float, float]:
    """(xmin, ymin, xmax, ymax) around (lat, lon) coords, padded by buffer_m.

    A cheap superset of the corridor — the exact "within buffer_m of the
    path" test happens per-place in Python — so the longitude padding uses
    the box's highest-|latitude| edge (where a metre is worth the most
    degrees) to be sure it never under-covers.

    Longitude may come back outside [-180, 180], exactly like geo.bbox_around's
    output, and overture.find_places_in_bbox folds such a box into two
    in-range ones. A path whose raw longitudes span more than half the globe
    has crossed the antimeridian rather than genuinely circled it (routes
    are capped at ROUTE_MAX_STRAIGHT_LINE_M, a few hundred km), so its
    western lons are unwrapped past +180 to give a tight wrapped box instead
    of a global latitude band.
    """
    lats = [lat for lat, _lon in coords]
    lons = [lon for _lat, lon in coords]
    if max(lons) - min(lons) > 180.0:
        lons = [lon + 360.0 if lon < 0.0 else lon for lon in lons]
    widest_lat = max(abs(min(lats)), abs(max(lats)))
    dlat = buffer_m / 111_320.0
    dlon = buffer_m / (111_320.0 * max(math.cos(math.radians(widest_lat)), 1e-6))
    return (
        min(lons) - dlon,
        max(min(lats) - dlat, -90.0),
        max(lons) + dlon,
        min(max(lats) + dlat, 90.0),
    )


def _point_to_segment_m(
    plat: float, plon: float, alat: float, alon: float, blat: float, blon: float
) -> tuple[float, float]:
    """(distance_m, t) from point P to segment A->B.

    t is P's projection along A->B, clamped to [0, 1].

    Works in a local equirectangular projection centred on A: longitude
    differences are scaled by cos(A's latitude) and both axes by metres per
    degree, which turns the segment test into plain 2D geometry. At corridor
    scale — graph edges are tens to a few hundred metres and max_detour_m
    caps the offset at 5km — that projection's distortion is well under a
    metre, far below the precision this filter needs. Longitude differences
    are wrapped into (-180, 180] first, so a segment or a place straddling
    the antimeridian still measures the short way round.
    """
    coslat = math.cos(math.radians(alat))
    m_per_deg = EARTH_RADIUS_M * math.pi / 180.0

    def xy(lat: float, lon: float) -> tuple[float, float]:
        dlon = ((lon - alon + 180.0) % 360.0) - 180.0
        return dlon * coslat * m_per_deg, (lat - alat) * m_per_deg

    px, py = xy(plat, plon)
    bx, by = xy(blat, blon)
    seg_sq = bx * bx + by * by
    if seg_sq <= 0.0:  # degenerate segment (duplicate coords): point distance
        return math.hypot(px, py), 0.0
    t = min(1.0, max(0.0, (px * bx + py * by) / seg_sq))
    return math.hypot(px - t * bx, py - t * by), t


def _nearest_on_path(
    plat: float, plon: float, path_points: list[tuple[float, float, float]]
) -> tuple[float, float]:
    """(distance_m, along_m) of the closest point on the path polyline to (plat, plon).

    Measures against the *segments* between consecutive path nodes, not the
    nodes alone: a place beside the middle of a long block is as much "on
    the way" as one beside a junction, and node-only distance would have
    reported it as up to half a block farther off than it is. along_m is
    interpolated between the two nodes' route distances at the same
    fraction t the closest point sits at.
    """
    if len(path_points) == 1:
        lat, lon, along_m = path_points[0]
        return _haversine_m(plat, plon, lat, lon), along_m
    best_m, best_along_m = math.inf, 0.0
    for i in range(len(path_points) - 1):
        alat, alon, a_along = path_points[i]
        blat, blon, b_along = path_points[i + 1]
        dist_m, t = _point_to_segment_m(plat, plon, alat, alon, blat, blon)
        if dist_m < best_m:
            best_m = dist_m
            best_along_m = a_along + t * (b_along - a_along)
    return best_m, best_along_m


def _path_chunks(
    path_points: list[tuple[float, float, float]], chunks: int
) -> list[list[tuple[float, float, float]]]:
    """Cut the path into <= `chunks` consecutive runs that overlap by one node.

    The overlap matters: a chunk boundary that merely abutted would leave
    the segment spanning it inside neither chunk's padded box, so a place
    beside that segment could be missed. Sharing the boundary node puts
    every segment wholly inside exactly one chunk.
    """
    if len(path_points) < 2:
        return [path_points]
    segments = len(path_points) - 1
    count = max(1, min(chunks, segments))
    return [
        path_points[i * segments // count : (i + 1) * segments // count + 1] for i in range(count)
    ]


def _corridor_candidates(
    path_points: list[tuple[float, float, float]],
    max_detour_m: float,
    category: str | None,
    name: str | None,
) -> tuple[list[dict], bool]:
    """(candidate places, capped) near the path, gathered chunk by chunk.

    One query per _path_chunks chunk over that chunk's own padded box, each
    with its own slice of the overture.BBOX_MAX_CANDIDATES budget, ranked by
    distance from the chunk's middle node — see CORRIDOR_BBOX_CHUNKS for why
    a single whole-route box is not enough. Rows are unioned and deduped by
    id (chunks overlap, and a place near a boundary legitimately falls in
    two boxes); `capped` is True if any chunk filled its own limit, meaning
    that stretch of the corridor held more candidates than were measured.
    """
    from placeroot import pmtiles as _pmtiles

    if _pmtiles.enabled() and not overture.dataset_is_pinned("places", "place") and path_points:
        all_coords = [(lat, lon) for lat, lon, _along in path_points]
        whole_bbox = _corridor_bbox(all_coords, max_detour_m)
        if -180.0 <= whole_bbox[0] <= whole_bbox[2] <= 180.0:
            mid_lat = (whole_bbox[1] + whole_bbox[3]) * 0.5
            mid_lon = (whole_bbox[0] + whole_bbox[2]) * 0.5
            half_diag = _haversine_m(mid_lat, mid_lon, whole_bbox[3], whole_bbox[2]) + 50.0
            if half_diag <= 5000.0:
                return overture.find_places_in_bbox(
                    whole_bbox,
                    category,
                    name,
                    limit=overture.BBOX_MAX_CANDIDATES,
                    near=(mid_lat, mid_lon),
                )

    chunks = _path_chunks(path_points, CORRIDOR_BBOX_CHUNKS)
    per_chunk_limit = max(1, overture.BBOX_MAX_CANDIDATES // len(chunks))

    def _query_chunk(chunk: list[tuple[float, float, float]]) -> tuple[list[dict], bool]:
        coords = [(lat, lon) for lat, lon, _along in chunk]
        bbox = _corridor_bbox(coords, max_detour_m)
        # Proximity ranking compares raw longitudes, so it is only
        # meaningful for a box that hasn't been unwrapped past the seam.
        mid_lat, mid_lon = coords[len(coords) // 2]
        near = (mid_lat, mid_lon) if -180.0 <= bbox[0] and bbox[2] <= 180.0 else None
        return overture.find_places_in_bbox(bbox, category, name, limit=per_chunk_limit, near=near)

    if len(chunks) > 1 and _pmtiles.enabled():
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            chunk_results = list(pool.map(_query_chunk, chunks))
    else:
        chunk_results = [_query_chunk(c) for c in chunks]

    by_key: dict = {}
    capped = False
    for rows, chunk_capped in chunk_results:
        capped = capped or chunk_capped
        for row in rows:
            key = row["id"] or ("", row["name"], row["lat"], row["lon"])
            by_key.setdefault(key, row)
    return list(by_key.values()), capped


def places_along_route(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    mode: str = "drive",
    category: str | None = None,
    name: str | None = None,
    max_detour_m: float = CORRIDOR_DEFAULT_DETOUR_M,
    limit: int = 10,
) -> dict:
    """Places within a corridor around the A->B route — "on the way" search (#171).

    Composes route()'s machinery with a find_places-style query: the same
    shortest path route() computes (see _shortest_path — identical caps,
    extraction retries, snapping and error taxonomy), but keeping the node
    path, then every candidate place near it (gathered chunk by chunk, see
    _corridor_candidates) is measured against the path.

    A place is "on the way" when the path polyline passes within
    max_detour_m of it — the distance is to the nearest point on the nearest
    *segment* (_nearest_on_path), not to the nearest node, so a place
    halfway along a long block counts exactly as much as one at a junction.
    Its reported detour_m is that distance doubled — an approximation of the
    round trip off and back onto the route, deliberately a *straight-line*
    one: measuring the true routed detour would mean a fresh Dijkstra per
    candidate. along_m is the route distance from the origin at that closest
    point, so an agent can say "about a third of the way there"; results are
    ordered by along_m (route order, not detour cost) so the list reads as
    an itinerary.

    More matches than `limit` are thinned to an even sample along the whole
    route rather than truncated to the first `limit` — a prefix would silently
    drop the far end of the journey — and the result is flagged
    "truncated": true so the caller knows to narrow or raise `limit`.

    max_detour_m must be a positive number no larger than
    CORRIDOR_MAX_DETOUR_M (5km, i.e. a ~10km round-trip detour); anything
    else raises ValueError, as does a non-finite coordinate. Raises
    UnsupportedMode, RouteTooLong and NoGraphNearby exactly as route() does,
    and returns route()'s {"error": "no_route", ...} when both endpoints
    snap but nothing connects them.

    Returns {"results": [find_places row + detour_m + along_m, ...],
    "route": {"distance_m", "duration_s", "mode"}}, plus "truncated": true
    with a "note" when the street graph hit MAX_GRAPH_SEGMENTS (the route
    itself may be suboptimal), a chunk of the corridor held more candidate
    places than its share of overture.BBOX_MAX_CANDIDATES (some "on the way"
    places were never measured — narrow with category/name or a smaller
    max_detour_m), or more than `limit` places were on the way.
    """
    if not _is_finite_number(max_detour_m) or max_detour_m <= 0:
        raise ValueError("max_detour_m must be a positive number")
    if max_detour_m > CORRIDOR_MAX_DETOUR_M:
        raise ValueError(
            f"max_detour_m={max_detour_m:.0f} exceeds the {CORRIDOR_MAX_DETOUR_M:.0f}m cap"
        )
    limit = max(0, min(int(limit), overture.MAX_ROWS))

    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    for value in (from_lat, from_lon, to_lat, to_lon):
        if not _is_finite_number(value):
            raise ValueError("from_lat/from_lon/to_lat/to_lon must be finite numbers")

    config = MODE_CONFIG[mode]
    cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
    straight_line_m = _haversine_m(from_lat, from_lon, to_lat, to_lon)
    if straight_line_m > cap_m:
        raise RouteTooLong(straight_line_m, cap_m)
    base_radius_m = max(straight_line_m / 2.0 * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M)
    if base_radius_m > config["max_radius_m"]:
        raise RouteTooLong(straight_line_m, cap_m)

    from placeroot import pmtiles as _pmtiles

    bake_time = mode == "drive"
    const_speed = config["default_speed_m_s"]
    dijkstra_speed = 1.0 if bake_time else const_speed
    pm_res = _pmtiles.route(
        from_lat,
        from_lon,
        to_lat,
        to_lon,
        base_radius_m,
        sorted(_excluded_classes_for(mode, ())),
        mode,
        config["respects_oneway"],
        bake_time,
        dijkstra_speed,
        max_tiles=400,
        want_path=True,
        want_shapes=False,
    )
    graph_truncated = False
    if pm_res is not None:
        duration_s, distance_m, pm_pts = pm_res
        if duration_s < 0.0:
            return _no_route_result(from_lat, from_lon, to_lat, to_lon, mode)
        if len(pm_pts) > CORRIDOR_MAX_PATH_NODES:
            step = (len(pm_pts) - 1) / (CORRIDOR_MAX_PATH_NODES - 1)
            path_points = [pm_pts[round(i * step)] for i in range(CORRIDOR_MAX_PATH_NODES)]
        else:
            path_points = pm_pts
    else:
        graph, found, _meta = _shortest_path(from_lat, from_lon, to_lat, to_lon, mode)
        if found is None:
            return _no_route_result(from_lat, from_lon, to_lat, to_lon, mode)
        duration_s, distance_m, path = found
        graph_truncated = graph.truncated
        sampled = _subsample_path(path, CORRIDOR_MAX_PATH_NODES)
        path_points = [(*graph.coords[node_id], along_m) for node_id, along_m in sampled]

    candidates, capped = _corridor_candidates(path_points, max_detour_m, category, name)

    rows = []
    for place in candidates:
        nearest_m, nearest_along_m = _nearest_on_path(place["lat"], place["lon"], path_points)
        if nearest_m > max_detour_m:
            continue
        rows.append(
            {**place, "detour_m": round(2 * nearest_m, 1), "along_m": round(nearest_along_m, 1)}
        )

    # Route order first (the itinerary reading), then the cheaper detour and
    # finally the id, so equal-position ties are still deterministic.
    rows.sort(key=lambda r: (r["along_m"], r["detour_m"], r["id"] or ""))

    result = {
        "results": _sample_evenly(rows, limit),
        "route": {
            "distance_m": round(distance_m, 1),
            "duration_s": round(duration_s, 1),
            "mode": mode,
        },
    }
    notes = []
    if graph_truncated:
        notes.append(
            "the street graph hit its size cap; this route may be suboptimal or incomplete"
        )
    if capped:
        notes.append(
            "part of the route's corridor holds more places than the candidate "
            "budget allows; some on-the-way places were not considered — narrow "
            "with category/name or a smaller max_detour_m"
        )
    if len(rows) > limit:
        notes.append(
            f"{len(rows)} places are on the way but limit is {limit}; the results "
            "are an even sample spanning the whole route, not the first "
            f"{limit} — raise limit or narrow with category/name to see more"
        )
    if notes:
        result["truncated"] = True
        result["note"] = "; ".join(notes)
    return result


def _dijkstra_costs_to_targets(
    graph: Graph, source: str, targets: set[str], speed_m_s: float
) -> dict[str, tuple[float, float]]:
    """{node_id: (seconds, distance_m)} for every node in `targets` reachable from source.

    One target-*less* Dijkstra that stops as soon as every target has been
    settled, instead of one target-terminated search per (source, target)
    pair: filling an n x n matrix then costs n searches rather than n(n-1).
    Relaxation is identical to _dijkstra_path_to_target's (outgoing
    adjacency only, so one-way edges stay respected and the matrix is
    legitimately asymmetric for cycle/drive), including the same
    dual-accumulation of time and true edge length in lockstep, so
    distance_m is exact even on a drive graph whose weights are baked
    seconds. Nodes not in the returned dict are unreachable from source.

    No predecessor table is kept — optimize_route reports costs only, never
    geometry (#161), so the path itself is never needed.
    """
    found: dict[str, tuple[float, float]] = {}
    remaining = set(targets)
    time_to: dict[str, float] = {source: 0.0}
    dist_to: dict[str, float] = {source: 0.0}
    heap = [(0.0, source)]
    while heap and remaining:
        t, node = heapq.heappop(heap)
        if t > time_to.get(node, math.inf):
            continue
        if node in remaining:
            remaining.discard(node)
            found[node] = (t, dist_to[node])
        for neighbor, weight, length_m in graph.adjacency[node]:
            nt = t + weight / speed_m_s
            if nt < time_to.get(neighbor, math.inf):
                time_to[neighbor] = nt
                dist_to[neighbor] = dist_to[node] + length_m
                heapq.heappush(heap, (nt, neighbor))
    return found


def _minimum_enclosing_center(points: list[tuple[float, float]]) -> tuple[float, float]:
    """(lat, lon) center of the smallest circle covering every point.

    Exact, not a heuristic: the minimum enclosing circle of a finite planar
    set is always determined by two of the points (as a diametral pair) or
    three (through their circumcircle), so with n <= OPTIMIZE_MAX_STOPS = 10
    a brute-force scan of every pair and every triple — the smallest
    candidate circle that covers all points wins — is both exact and
    trivially cheap (45 pairs + 120 triples, each checked against 10 points).
    No Welzl recursion, no randomization, no degenerate-input surprises.

    The search runs in a local equirectangular projection in meters around
    the points' bbox center, with longitudes unwrapped relative to that
    reference so the +/-180 seam is just another straight line (same trick
    _midpoint uses). The projection is only used to *choose* the center;
    the caller re-measures the true haversine distance to every point from
    the returned center, so any projection distortion costs at most a
    slightly-larger-than-optimal radius, never a point outside the circle.
    """
    lats = [lat for lat, _ in points]
    lons = _unwrapped_lons([lon for _, lon in points])
    ref_lat = (min(lats) + max(lats)) / 2.0
    ref_lon = (min(lons) + max(lons)) / 2.0
    m_per_deg_lat = 111_320.0
    m_per_deg_lon = 111_320.0 * max(math.cos(math.radians(ref_lat)), 1e-6)
    xy = [
        ((lon - ref_lon) * m_per_deg_lon, (lat - ref_lat) * m_per_deg_lat)
        for lat, lon in zip(lats, lons)
    ]

    def covers(cx: float, cy: float, r: float) -> bool:
        # 1mm slack absorbs the float noise in the circumcenter arithmetic,
        # which would otherwise reject the very circle it just constructed.
        limit = (r + 1e-3) ** 2
        return all((x - cx) ** 2 + (y - cy) ** 2 <= limit for x, y in xy)

    best: tuple[float, float, float] | None = None  # (r, cx, cy)
    n = len(xy)
    for i in range(n):
        ax, ay = xy[i]
        for j in range(i + 1, n):
            bx, by = xy[j]
            cx, cy = (ax + bx) / 2.0, (ay + by) / 2.0
            r = math.hypot(bx - ax, by - ay) / 2.0
            if (best is None or r < best[0]) and covers(cx, cy, r):
                best = (r, cx, cy)
    if best is None:
        for i in range(n):
            ax, ay = xy[i]
            for j in range(i + 1, n):
                bx, by = xy[j]
                for k in range(j + 1, n):
                    cx0, cy0 = xy[k]
                    d = 2.0 * (ax * (by - cy0) + bx * (cy0 - ay) + cx0 * (ay - by))
                    if abs(d) < 1e-9:  # collinear: no circumcircle
                        continue
                    a2 = ax * ax + ay * ay
                    b2 = bx * bx + by * by
                    c2 = cx0 * cx0 + cy0 * cy0
                    ux = (a2 * (by - cy0) + b2 * (cy0 - ay) + c2 * (ay - by)) / d
                    uy = (a2 * (cx0 - bx) + b2 * (ax - cx0) + c2 * (bx - ax)) / d
                    r = math.hypot(ax - ux, ay - uy)
                    if (best is None or r < best[0]) and covers(ux, uy, r):
                        best = (r, ux, uy)
    if best is None:  # pragma: no cover - unreachable for a finite point set
        best = (0.0, 0.0, 0.0)

    _, cx, cy = best
    center_lat = ref_lat + cy / m_per_deg_lat
    center_lon = ((ref_lon + cx / m_per_deg_lon + 180.0) % 360.0) - 180.0
    return center_lat, center_lon


def _unwrapped_lons(lons: list[float]) -> list[float]:
    """Longitudes shifted by multiples of 360 so the set is contiguous.

    Same seam problem _midpoint solves for two points, generalized: a set
    straddling +/-180 (179.9, -179.9) has a 0.2-degree true extent but a
    359.8-degree naive one, which would put the bbox center on the far side
    of the globe. Anchor on the first longitude and pull every other one
    into [anchor - 180, anchor + 180]; stop sets are capped well under
    180 degrees wide by the per-mode radius cap, so that window always
    holds the whole set.
    """
    anchor = lons[0]
    return [lon + 360.0 * round((anchor - lon) / 360.0) for lon in lons]


def _stops_extraction_geometry(
    points: list[tuple[float, float]], mode: str
) -> tuple[float, float, float]:
    """(center_lat, center_lon, base_radius_m) for one graph covering every stop.

    Two separate jobs, deliberately decoupled — conflating them is what the
    first cut of this function got wrong twice, once in each direction.

    ACCEPTANCE is on the stop set's SPAN: the largest straight-line distance
    between any two stops, checked against ROUTE_MAX_STRAIGHT_LINE_M[mode].
    That is exactly the rule route() applies to its (only) pair, generalized
    to n, and it is the number the tool descriptions advertise. Capping the
    smallest-enclosing-circle RADIUS at ROUTE_MAX_ENCLOSING_RADIUS_M instead
    would look equivalent — it is, for two points, where the enclosing circle
    is the diametral one — but for n >= 3 the enclosing radius runs up to
    span / sqrt(3) (Jung's theorem, attained by an equilateral triple), so it
    would reject stop sets whose span is comfortably under the published cap:
    an isoceles triple with a 7.5km base and an 80-degree apex spans 7492m,
    inside walk's 7520m cap, yet has an enclosing radius of 4982m against a
    3760m radius cap. Every pair of those stops routes fine through route();
    the tour must not be refused.

    SIZING uses the smallest enclosing circle and nothing else: center from
    _minimum_enclosing_center, radius = (true haversine distance from that
    center to the furthest stop) * RADIUS_BUFFER + SNAP_RADIUS_M. Containment
    is therefore by *construction*, not by a geometric bound — every stop
    sits at least SNAP_RADIUS_M inside the circle whatever the center is.
    That is what the original diametral-midpoint version got wrong in the
    other direction: it centered on the diametral pair's midpoint, which can
    be sqrt(3)/2 ~= 0.866 * span from the third vertex while covering only
    0.625 * span + 300m, so an equilateral triple ~6.5km apart left its third
    stop outside the extracted graph and failed with NoGraphNearby.

    The consequence of accepting on span while sizing on the enclosing circle
    is that an n >= 3 extraction radius can exceed the pair-derived radius cap
    by up to 2/sqrt(3) ~= 1.155x. That widened bound is named and enforced as
    STOPS_MAX_EXTRACTION_RADIUS_M (see it for why paying it is the honest
    choice); _snap_and_cost_stops passes it to the graph builder so the
    extraction is never silently clamped back down to a circle that misses a
    stop.

    Raises RouteTooLong if the span exceeds ROUTE_MAX_STRAIGHT_LINE_M[mode],
    with route()'s own message for a two-stop call.
    """
    span_m = max(
        _haversine_m(alat, alon, blat, blon)
        for (alat, alon), (blat, blon) in itertools.combinations(points, 2)
    )
    cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
    if span_m > cap_m:
        # For two stops this is route()'s exact wording; for more, the label
        # names what was actually measured (the widest pair), never a derived
        # diameter larger than any real separation.
        if len(points) == 2:
            raise RouteTooLong(span_m, cap_m)
        raise RouteTooLong(span_m, cap_m, label="the widest pair of stops' straight-line distance")

    if len(points) == 2:
        # Two stops are route()'s own case: take its expression verbatim
        # (great-circle midpoint, half the straight-line distance) so a pair
        # gets bit-identical geometry and an identical cap decision whether
        # it arrives through route() or through optimize_route().
        (alat, alon), (blat, blon) = points
        center_lat, center_lon = _midpoint(alat, alon, blat, blon)
        enclosing_radius_m = span_m / 2.0
    else:
        center_lat, center_lon = _minimum_enclosing_center(points)
        enclosing_radius_m = max(
            _haversine_m(center_lat, center_lon, lat, lon) for lat, lon in points
        )

    base_radius_m = max(enclosing_radius_m * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M)
    if base_radius_m > _stops_radius_cap_m(points, mode):
        # Redundant safety net, exactly as in _shortest_path: the extraction
        # cap is derived from the span cap through this very relation (via
        # Jung's bound for n >= 3), so only floating-point / projection edge
        # cases can land here. Report the honest, advertised span cap.
        raise RouteTooLong(span_m, cap_m, label="the widest pair of stops' straight-line distance")
    return center_lat, center_lon, base_radius_m


def _stops_radius_cap_m(points: list[tuple[float, float]], mode: str) -> float:
    """Largest extraction radius optimize_route may use for this stop set.

    Two stops get route()'s own cap verbatim (MODE_CONFIG's max_radius_m), so
    a pair arriving through optimize_route is treated bit-identically to one
    arriving through route(). Three or more get the wider, Jung-derived
    STOPS_MAX_EXTRACTION_RADIUS_M — see that constant — widened further by a
    latitude-aware distortion allowance: _minimum_enclosing_center chooses
    its center in an equirectangular projection whose lon scale (cos of the
    set's mid-latitude) is off by ~ tan(lat) * lat_extent/2 relative at each
    stop, so the re-measured haversine radius can exceed the planar Jung
    bound by about that fraction — past the flat JUNG_BOUND_HEADROOM from
    ~65 degrees latitude up. Without this term a near-cap, near-equilateral
    triple at high latitude was wrongly rejected route_too_long by the
    safety net in _stops_extraction_geometry even though every pair of its
    stops is inside the published span cap. The full lat_extent (twice the
    mid-to-edge first-order estimate) is a deliberate cushion — the same
    scale error also perturbs the projected span the planar bound is taken
    over — and the whole headroom is clamped at sqrt(3), i.e. a cap of
    span_cap * RADIUS_BUFFER + SNAP_RADIUS_M: a center further from a stop
    than the whole span is worse than centering on any stop and deserves to
    be caught, and near the poles (where tan blows up) the safety net would
    otherwise be vacuous.
    """
    if len(points) == 2:
        return MODE_CONFIG[mode]["max_radius_m"]
    lats = [lat for lat, _ in points]
    lat_extent_rad = math.radians(max(lats) - min(lats))
    worst_tan = max(abs(math.tan(math.radians(lat))) for lat in lats)
    headroom = min(JUNG_BOUND_HEADROOM + worst_tan * lat_extent_rad, math.sqrt(3.0))
    span_cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
    return span_cap_m / math.sqrt(3.0) * headroom * RADIUS_BUFFER + SNAP_RADIUS_M


def _snap_and_cost_stops(
    points: list[tuple[float, float]], mode: str
) -> tuple[Graph, list[list[float]], list[list[float]], set[tuple[int, int]]]:
    """(graph, time matrix, distance matrix, estimated cells) for the stop set.

    The whole point of the shared extraction: an n-stop tour needs an n x n
    cost matrix, and building a graph per pair would mean up to 90 upstream
    scans for 10 stops. Instead one graph covers the whole stop set (see
    _stops_extraction_geometry), every stop snaps into it once, and the
    matrices come from n target-less Dijkstras over it (_cost_matrices).

    Widen-and-retry mirrors _shortest_path — including on connectivity, not
    just on snapping. A non-final radius that yields an empty graph or fails
    to snap some stop just moves on to the next, larger radius; only the
    last radius's failure raises NoGraphNearby, labeled with the index of
    the stop that couldn't be snapped. And a radius at which every stop
    snaps but some matrix cell is unreachable also retries wider before
    settling for estimates: the connecting road can bulge just outside the
    base circle exactly as a shortest path can in _shortest_path, and
    returning straight-line "estimated" legs for a pair that route() would
    route via its own 1.6x retry would be both wrong-ish and inconsistent.
    A snap failure at the wider radius (the size cap can truncate segments
    away) falls back to the smaller radius's estimated matrices rather than
    raising, and if both radii produce estimates the one with fewer wins.
    """
    center_lat, center_lon, base_radius_m = _stops_extraction_geometry(points, mode)
    max_radius_m = _stops_radius_cap_m(points, mode)
    radii_m = [base_radius_m]
    retry_radius_m = min(base_radius_m * ROUTE_RADIUS_RETRY_FACTOR, max_radius_m)
    if retry_radius_m > base_radius_m:
        radii_m.append(retry_radius_m)

    best: tuple[Graph, list[list[float]], list[list[float]], set[tuple[int, int]]] | None = None
    for i, radius_m in enumerate(radii_m):
        is_last = i == len(radii_m) - 1
        graph = _get_or_build_graph(
            center_lat,
            center_lon,
            radius_m,
            mode,
            speed_m_s=None,
            radius_cap_m=max_radius_m,
            pad=i == 0,  # the retry is already widened; see ROUTE_RADIUS_RETRY_FACTOR
        )
        if graph.node_count() == 0:
            if is_last and best is None:
                raise NoGraphNearby(center_lat, center_lon, radius_m, mode=mode)
            continue
        nodes: list[str] = []
        failed_idx = None
        for idx, (lat, lon) in enumerate(points):
            node = snap_to_graph(graph, lat, lon)
            if node is None:
                failed_idx = idx
                break
            nodes.append(node)
        if failed_idx is not None:
            if is_last and best is None:
                flat, flon = points[failed_idx]
                raise NoGraphNearby(flat, flon, radius_m, label=f"stops[{failed_idx}]", mode=mode)
            continue
        time_m, dist_m, estimated = _cost_matrices(graph, nodes, points, mode)
        if not estimated:
            return graph, time_m, dist_m, estimated
        if best is None or len(estimated) < len(best[3]):
            best = (graph, time_m, dist_m, estimated)
    if best is None:  # pragma: no cover - the last radius returns, records, or raises
        raise AssertionError("unreachable: the last radius returns, records, or raises")
    return best


def _estimated_cell(
    a: tuple[float, float], b: tuple[float, float], mode: str
) -> tuple[float, float]:
    """(seconds, distance_m) fallback for an unroutable ordered pair of stops.

    Straight-line distance x UNROUTABLE_DETOUR_FACTOR, divided by the mode's
    nominal speed (ESTIMATED_DRIVE_SPEED_M_S for drive, which has no single
    speed). Symmetric by construction — a network gap has no direction — and
    always flagged: see optimize_route's per-leg "estimated" and the note it
    attaches.
    """
    straight_m = _haversine_m(*a, *b)
    distance_m = straight_m * UNROUTABLE_DETOUR_FACTOR
    speed_m_s = MODE_CONFIG[mode]["default_speed_m_s"] or ESTIMATED_DRIVE_SPEED_M_S
    return distance_m / speed_m_s, distance_m


def _cost_matrices(
    graph: Graph, nodes: list[str], points: list[tuple[float, float]], mode: str
) -> tuple[list[list[float]], list[list[float]], set[tuple[int, int]]]:
    """(time matrix, distance matrix, estimated cells) over the snapped stops.

    n target-less Dijkstras, one per stop, each settling every other stop's
    node (_dijkstra_costs_to_targets). Directed: for cycle/drive the graph
    carries one-way edges, so time[i][j] != time[j][i] in general and the
    matrix must be solved as an *asymmetric* TSP.

    Two stops that snap to the same node give a genuine zero-cost cell (they
    are the same place as far as the street graph is concerned), not an
    estimate. Cells whose Dijkstra never reached the target fall back to
    _estimated_cell and are reported in the third return value as (i, j)
    pairs.
    """
    n = len(nodes)
    const_speed = MODE_CONFIG[mode]["default_speed_m_s"]
    speed = 1.0 if graph.weight_is_time else const_speed
    time_m = [[0.0] * n for _ in range(n)]
    dist_m = [[0.0] * n for _ in range(n)]
    estimated: set[tuple[int, int]] = set()
    for i in range(n):
        targets = {nodes[j] for j in range(n) if j != i}
        reached = _dijkstra_costs_to_targets(graph, nodes[i], targets, speed)
        for j in range(n):
            if i == j:
                continue
            cost = reached.get(nodes[j])
            if cost is None:
                time_m[i][j], dist_m[i][j] = _estimated_cell(points[i], points[j], mode)
                estimated.add((i, j))
            else:
                time_m[i][j], dist_m[i][j] = cost
    return time_m, dist_m, estimated


def solve_tsp(cost: list[list[float]], start_index: int = 0, roundtrip: bool = True) -> list[int]:
    """Exact minimum-cost visiting order over an asymmetric cost matrix.

    Held-Karp dynamic programming: state (visited set, current stop) ->
    cheapest prefix, so the whole search is O(2^n * n^2) rather than O(n!).
    At the OPTIMIZE_MAX_STOPS ceiling of 10 that is ~102k transitions of
    plain Python — milliseconds — and the answer is *exact*, not a
    nearest-neighbour or 2-opt heuristic. `cost` may be asymmetric (drive
    one-ways make it so); nothing here assumes cost[i][j] == cost[j][i].

    The order always starts at start_index. roundtrip=True costs the return
    leg to start_index but does not repeat it in the returned order;
    roundtrip=False is an open path that ends wherever is cheapest.

    Ties are broken deterministically, toward the lexicographically smallest
    order: each state keeps the lex-smallest prefix among its equal-cost
    prefixes, which is enough for a global lex-min optimum because the cost
    of the *suffix* from a state depends only on that state, never on how it
    was reached — so two equal-total-cost solutions passing through the same
    state must have equal-cost prefixes there. Without this a symmetric
    matrix would return a tour or its mirror image arbitrarily. "Equal" is
    equal to within OPTIMIZE_TIE_EPSILON_S, because the two mirror tours of
    a symmetric matrix sum the same legs in a different order and so differ
    in the last floating-point bits — an exact comparison would make the
    tie-break turn on rounding noise, which is precisely what it exists to
    remove.
    """
    n = len(cost)
    if n == 1:
        return [start_index]
    full = (1 << n) - 1

    def better(
        candidate: tuple[float, tuple[int, ...]], current: tuple[float, tuple[int, ...]]
    ) -> bool:
        if candidate[0] < current[0] - OPTIMIZE_TIE_EPSILON_S:
            return True
        if current[0] < candidate[0] - OPTIMIZE_TIE_EPSILON_S:
            return False
        return candidate[1] < current[1]

    # best[(mask, j)] = (cost so far, order tuple) for the cheapest (then
    # lex-smallest) prefix that starts at start_index, visits exactly mask,
    # and currently sits at j.
    best: dict[tuple[int, int], tuple[float, tuple[int, ...]]] = {
        (1 << start_index, start_index): (0.0, (start_index,))
    }
    for mask in range(full + 1):
        if not mask & (1 << start_index):
            continue
        for j in range(n):
            entry = best.get((mask, j))
            if entry is None:
                continue
            cost_so_far, order = entry
            for k in range(n):
                if mask & (1 << k):
                    continue
                key = (mask | (1 << k), k)
                candidate = (cost_so_far + cost[j][k], order + (k,))
                current = best.get(key)
                if current is None or better(candidate, current):
                    best[key] = candidate

    winner = None
    for j in range(n):
        entry = best.get((full, j))
        if entry is None:
            continue
        total, order = entry
        if roundtrip:
            total += cost[j][start_index]
        if winner is None or better((total, order), winner):
            winner = (total, order)
    return list(winner[1])


def optimize_route(
    stops: list[tuple[float, float]],
    mode: str = "drive",
    roundtrip: bool = True,
    start_index: int = 0,
    keep_order: bool = False,
) -> dict:
    """Cheapest visiting order over 2-10 stops — a small, exactly-solved TSP (#177).

    Answers "what order should I do these errands in": builds ONE street
    graph covering every stop (see _stops_extraction_geometry — accepted on
    the same straight-line span cap route() uses, sized from the stops'
    smallest enclosing circle), snaps all of them into it once, fills an n x n cost matrix with
    n target-less Dijkstras (_cost_matrices — one per stop, not one per
    pair, retried once at a wider radius if any cell is unreachable, just
    as route() retries its path search — see _snap_and_cost_stops), and
    solves it exactly with Held-Karp (solve_tsp). No polyline or
    geometry comes back, same as route() (#161): just the order, the legs'
    distance/duration, and the totals.

    The matrix is *directed*: cycle and drive respect Overture's one-way
    restrictions, so i->j and j->i can differ and the tour is solved as an
    asymmetric TSP. The objective minimized is total duration (the routing
    cost model's own currency); total_distance_m is reported for whichever
    order that picks, not separately minimized.

    start_index (default 0) is fixed as the first stop. roundtrip=True (the
    default) returns to it — the last leg closes the cycle, though the start
    is not repeated in "order" — while roundtrip=False leaves an open path
    ending wherever is cheapest.

    keep_order=True skips the TSP entirely (#423): the stops are visited in
    the order they were given, and everything else — the one shared graph,
    the snapping, the directed matrices, the legs and totals, the estimated
    fallback — is the same machinery, so a fixed-order itinerary costs one
    extraction rather than the n-1 cold route() calls a caller would
    otherwise chain. Only the legs the itinerary actually walks are read out
    of the matrices; the rest of the n x n fill is the shared Dijkstra
    sweep's own by-product, not extra work. Because the given order IS the
    answer, start_index has nothing to fix and must stay 0 (ValueError
    otherwise); roundtrip still chooses whether the last leg closes back to
    the first stop.

    A pair of stops that nothing connects does not fail the call: that cell
    falls back to straight-line distance x UNROUTABLE_DETOUR_FACTOR, its
    leg carries "estimated": true, and the response carries a note naming
    every estimated leg. Raises UnsupportedMode for an unknown mode,
    ValueError for a bad stop count / start_index / non-finite coordinate,
    RouteTooLong if the widest pair of stops is further apart than the
    mode's straight-line cap (rejected before any extraction — the very
    same span rule route() applies to its two points), and NoGraphNearby —
    labeled with the offending stop's index — if some stop never snaps to a
    usable street node.

    Returns {"order", "legs", "total_distance_m", "total_duration_s",
    "mode", "roundtrip"}, plus "keep_order": True when the order was fixed
    by the caller, and "truncated"/"note" when the street graph hit its size
    cap or any leg is estimated.
    """
    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    if not OPTIMIZE_MIN_STOPS <= len(stops) <= OPTIMIZE_MAX_STOPS:
        raise ValueError(
            f"stops must hold between {OPTIMIZE_MIN_STOPS} and {OPTIMIZE_MAX_STOPS} "
            f"points, got {len(stops)}"
        )
    for idx, point in enumerate(stops):
        for value in point:
            if not _is_finite_number(value):
                raise ValueError(f"stops[{idx}]: lat and lon must be finite numbers")
    if not isinstance(start_index, int) or isinstance(start_index, bool):
        raise ValueError("start_index must be an integer")
    if not 0 <= start_index < len(stops):
        raise ValueError(f"start_index={start_index} is out of range for {len(stops)} stops")
    if keep_order and start_index != 0:
        raise ValueError(
            "keep_order=True visits the stops as given, so start_index must be 0, "
            f"got {start_index}"
        )

    points = [(float(lat), float(lon)) for lat, lon in stops]
    graph, time_m, dist_m, estimated = _snap_and_cost_stops(points, mode)

    if keep_order:
        order = list(range(len(points)))
    else:
        order = solve_tsp(time_m, start_index=start_index, roundtrip=roundtrip)
    pairs = list(zip(order, order[1:]))
    if roundtrip:
        pairs.append((order[-1], order[0]))

    legs = []
    total_distance_m = 0.0
    total_duration_s = 0.0
    estimated_legs = []
    for i, j in pairs:
        leg = {
            "from_idx": i,
            "to_idx": j,
            "distance_m": round(dist_m[i][j], 1),
            "duration_s": round(time_m[i][j], 1),
        }
        if (i, j) in estimated:
            leg["estimated"] = True
            estimated_legs.append(f"{i}->{j}")
        total_distance_m += dist_m[i][j]
        total_duration_s += time_m[i][j]
        legs.append(leg)

    result = {
        "order": order,
        "legs": legs,
        "total_distance_m": round(total_distance_m, 1),
        "total_duration_s": round(total_duration_s, 1),
        "mode": mode,
        "roundtrip": roundtrip,
    }
    if keep_order:
        result["keep_order"] = True

    notes = []
    truncated = False
    if estimated_legs:
        # Deliberately NOT "truncated": nothing was dropped to fit a budget,
        # and the server's global advice for truncated ("narrow the query")
        # would be wrong here. A separate top-level flag plus a note naming
        # the legs says exactly what happened.
        result["estimated"] = True
        # No order was chosen under keep_order, so the usual "may not be
        # optimal" tail would be describing a decision nobody made.
        tail = (
            "so those legs' numbers are approximate"
            if keep_order
            else "so the chosen order may not be optimal"
        )
        notes.append(
            f"no route connects {len(estimated_legs)} leg(s) ({', '.join(estimated_legs)}); "
            f"their distance is a straight-line estimate x{UNROUTABLE_DETOUR_FACTOR} "
            f'(flagged "estimated": true), {tail}'
        )
    if graph.truncated:
        truncated = True
        cap_tail = (
            "these legs may be incomplete"
            if keep_order
            else "this order may be suboptimal or incomplete"
        )
        notes.append(f"the street graph hit its size cap; {cap_tail}")

    def finish(payload: dict, extra_notes: list[str], is_truncated: bool) -> dict:
        """The response exactly as it will be returned — notes and flag included."""
        out = dict(payload)
        if is_truncated:
            out["truncated"] = True
        all_notes = notes + extra_notes
        if all_notes:
            out["note"] = "; ".join(all_notes)
        return out

    # Bounded by construction — OPTIMIZE_MAX_STOPS caps the tour at 10 legs
    # of five short scalar fields — so this can only fire under a
    # deliberately tiny PLACEROOT_TOKEN_BUDGET. When it does, the legs are
    # the droppable detail: `order` plus the totals is the answer, and
    # dropping *rows* of legs (apply_budget's usual move) would leave a leg
    # list that no longer covers the order it describes.
    #
    # Both sides of the check are measured on the *finished* response: the
    # "truncated" flag and the ~30-token note the drop itself adds are part
    # of what ships, so estimating the bare payload and appending the note
    # afterwards would let the answer overrun the budget it just checked
    # against (a 40-token budget returned 61 tokens).
    final = finish(result, [], truncated)
    if budget.estimate_tokens(final) > budget.token_budget():
        result.pop("legs")
        final = finish(
            result,
            [
                "per-leg distances/durations were dropped to fit the token budget; "
                "the order and the totals are complete"
            ],
            True,
        )
    return final


# Speed-model honesty line every travel_time_matrix response carries (#360):
# these are the same posted-speed / constant-speed numbers route() and
# optimize_route() already use, not measured or live traffic times.
_TRAVEL_TIME_MATRIX_DURATIONS_NOTE = (
    "durations are speed-model estimates over the open street graph (walk "
    "1.4 m/s, cycle 4.2 m/s, drive from Overture's speed_limits or a "
    "class-based default) — not live traffic"
)


def _od_matrix(
    graph: Graph,
    origin_nodes: list[str | None],
    dest_nodes: list[str | None],
    mode: str,
) -> tuple[list[list[tuple[float, float] | None]], int]:
    """(elements grid, unroutable_count) of (seconds, distance_m) per (origin, dest).

    The rectangular counterpart to _cost_matrices: one target-less Dijkstra
    per origin (_dijkstra_costs_to_targets), settling every destination
    node at once, instead of one target-terminated search per pair — an
    m x n matrix costs m searches, not m x n. Unlike _cost_matrices, an
    unroutable cell (snap failure on either endpoint, or nothing connects
    them) is recorded as None rather than an estimated straight-line
    fallback: a caller reading "duration_min"/"distance_m" off this matrix
    expects a routed number or an honest "unroutable", never a value
    dressed up as routed when it wasn't.
    """
    const_speed = MODE_CONFIG[mode]["default_speed_m_s"]
    speed = 1.0 if graph.weight_is_time else const_speed
    targets_all = {node for node in dest_nodes if node is not None}
    grid: list[list[tuple[float, float] | None]] = []
    unroutable = 0
    for src in origin_nodes:
        row: list[tuple[float, float] | None] = [None] * len(dest_nodes)
        if src is None:
            unroutable += len(dest_nodes)
            grid.append(row)
            continue
        reached = _dijkstra_costs_to_targets(graph, src, targets_all, speed) if targets_all else {}
        for j, dst in enumerate(dest_nodes):
            if dst is None:
                unroutable += 1
                continue
            cost = reached.get(dst)
            if cost is None:
                unroutable += 1
            else:
                row[j] = cost
        grid.append(row)
    return grid, unroutable


def _travel_time_matrix_shared_graph(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
    mode: str,
) -> tuple[list[list[tuple[float, float] | None]], int, bool] | None:
    """One shared-graph attempt covering every origin and destination, or None.

    Returns (grid, unroutable_count, graph_truncated) — the last element is
    the extraction Graph's own truncated flag, so a matrix filled from a
    size-capped graph can say so instead of presenting unroutable cells as
    genuinely disconnected — or None when the point set doesn't fit one
    shared graph and travel_time_matrix must fall back to a route() call
    per pair.

    Reuses optimize_route's extraction-geometry and widen-and-retry
    machinery (_stops_extraction_geometry / _stops_radius_cap_m /
    _get_or_build_graph) over the combined origins+destinations point set,
    but the ACCEPTANCE gate is the matrix's own: only origin<->destination
    separations are ever routed (no cell needs an origin<->origin or
    destination<->destination path), so the mode's straight-line cap is
    checked against the widest CROSS pair, not the combined set's span.
    When the cross pairs all fit but the combined enclosing circle outgrows
    the extraction cap optimize_route already pays (origins far apart with
    destinations in the middle can span up to twice the widest cross pair),
    returns None rather than building an oversized graph.

    Raises NoGraphNearby only when nothing in the combined set ever snaps
    to a usable graph node at any tried radius, matching route()'s and
    optimize_route()'s own top-level failure for "no street data anywhere
    near here". A partial snap — some points on real streets, one point
    off the network entirely — folds that point's pairs into the
    unroutable count instead of raising, the same "still return a matrix"
    spirit as distance_matrix.
    """
    combined = list(origins) + list(destinations)
    n_origins = len(origins)
    cap_m = ROUTE_MAX_STRAIGHT_LINE_M[mode]
    cross_span_m = max(
        _haversine_m(olat, olon, dlat, dlon)
        for olat, olon in origins
        for dlat, dlon in destinations
    )
    if cross_span_m > cap_m:
        # At least one actual matrix cell exceeds route()'s own cap; the
        # per-pair fallback answers what it can and folds that pair to an
        # honest unroutable cell.
        return None
    try:
        center_lat, center_lon, base_radius_m = _stops_extraction_geometry(combined, mode)
    except RouteTooLong:
        # The combined SPAN over the cap is an origin<->origin or
        # destination<->destination separation no cell routes (every cross
        # pair passed above). Size directly on the combined set's enclosing
        # circle instead, keeping the same extraction-radius cap
        # optimize_route pays — past that, fall back per pair.
        center_lat, center_lon = _minimum_enclosing_center(combined)
        enclosing_radius_m = max(
            _haversine_m(center_lat, center_lon, lat, lon) for lat, lon in combined
        )
        base_radius_m = max(enclosing_radius_m * RADIUS_BUFFER + SNAP_RADIUS_M, ROUTE_MIN_RADIUS_M)
        if base_radius_m > _stops_radius_cap_m(combined, mode):
            return None

    max_radius_m = _stops_radius_cap_m(combined, mode)
    radii_m = [base_radius_m]
    retry_radius_m = min(base_radius_m * ROUTE_RADIUS_RETRY_FACTOR, max_radius_m)
    if retry_radius_m > base_radius_m:
        radii_m.append(retry_radius_m)

    best: tuple[list[list[tuple[float, float] | None]], int, bool] | None = None
    for i, radius_m in enumerate(radii_m):
        is_last = i == len(radii_m) - 1
        graph = _get_or_build_graph(
            center_lat,
            center_lon,
            radius_m,
            mode,
            speed_m_s=None,
            radius_cap_m=max_radius_m,
            pad=i == 0,  # the retry is already widened; see ROUTE_RADIUS_RETRY_FACTOR
        )
        if graph.node_count() == 0:
            if is_last and best is None:
                raise NoGraphNearby(center_lat, center_lon, radius_m, mode=mode)
            continue
        nodes = [snap_to_graph(graph, lat, lon) for lat, lon in combined]
        if all(node is None for node in nodes):
            if is_last and best is None:
                raise NoGraphNearby(center_lat, center_lon, radius_m, mode=mode)
            continue
        grid, unroutable = _od_matrix(graph, nodes[:n_origins], nodes[n_origins:], mode)
        if unroutable == 0:
            return grid, unroutable, graph.truncated
        if best is None or unroutable < best[1]:
            best = (grid, unroutable, graph.truncated)
    if best is None:  # pragma: no cover - the last radius returns, records, or raises
        raise AssertionError("unreachable: the last radius returns, records, or raises")
    return best


def _travel_time_matrix_fallback(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
    mode: str,
) -> tuple[list[list[tuple[float, float] | None]], bool]:
    """Per-pair route() fallback for a point set too spread out for one shared graph.

    There is no single extraction circle covering every origin and
    destination at once (see _travel_time_matrix_shared_graph), so each
    (origin, destination) pair is answered exactly as route() would answer
    it standalone — up to 25 calls for the 5x5 cap. A pair that comes back
    RouteTooLong, NoGraphNearby, or a structured no_route result folds to
    an unroutable (None) cell rather than failing the whole matrix — except
    that when EVERY pair fails with NoGraphNearby, the last one is
    re-raised: no street data exists anywhere near any pair, which is
    route()'s and the shared-graph path's own top-level failure, not a
    matrix of nulls.

    Returns (grid, truncated): truncated is the OR of the per-pair route()
    responses' own "truncated" flags, so a matrix stitched from size-capped
    extractions stays as honest as the routes it is made of.
    """
    grid: list[list[tuple[float, float] | None]] = []
    truncated = False
    no_graph_count = 0
    last_no_graph: NoGraphNearby | None = None
    for olat, olon in origins:
        row: list[tuple[float, float] | None] = []
        for dlat, dlon in destinations:
            try:
                result = route(olat, olon, dlat, dlon, mode=mode)
            except RouteTooLong:
                row.append(None)
                continue
            except NoGraphNearby as exc:
                no_graph_count += 1
                last_no_graph = exc
                row.append(None)
                continue
            if "error" in result:
                row.append(None)
            else:
                if result.get("truncated"):
                    truncated = True
                row.append((result["duration_s"], result["distance_m"]))
        grid.append(row)
    if last_no_graph is not None and no_graph_count == len(origins) * len(destinations):
        raise last_no_graph
    return grid, truncated


def travel_time_matrix(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
    mode: str = "walk",
) -> dict:
    """Routed duration + distance between every origin and every destination (#360).

    The routed counterpart to a plain haversine distance matrix: origins
    and destinations are each a list of (lat, lon) points, and every
    element comes from a real shortest-path search over Overture's street
    graph (route()'s own cost model), not a straight-line guess.

    When every origin<->destination pair fits inside the mode's
    straight-line cap and the combined point set's bounding circle fits the
    extraction cap, builds ONE shared, cached street graph, snaps every
    point into it once, and fills the matrix with one target-less Dijkstra
    per origin against every destination at once
    (_travel_time_matrix_shared_graph) — the same reuse idea optimize_route
    uses for its cost matrix, just rectangular instead of square. When the
    points are too spread out for one shared graph, falls back to a route()
    call per pair (_travel_time_matrix_fallback, <=25 calls for the 5x5
    cap).

    An unroutable pair — a snap failure on either endpoint, a disconnected
    fragment, or (fallback mode only) a pair whose straight-line distance
    alone exceeds route()'s cap — does not fail the call: that element's
    duration_min/distance_m come back None with a "note": "unroutable",
    and the matrix still returns. Raises NoGraphNearby only when nothing in
    the combined point set ever snaps to a usable street node anywhere —
    the shared-graph area has no usable street data at all, or every single
    fallback pair failed with NoGraphNearby — matching route()'s own
    top-level failure rather than a matrix of nulls; the caller
    (server.travel_time_matrix) turns that into a structured {"error":
    "no_graph_nearby"}, same as route() and optimize_route() do.

    Returns {"mode", "elements": [{"origin_idx", "dest_idx", "duration_min",
    "distance_m"}, ...], "durations_note"}, flat and origin-major (all
    destinations for origin 0, then origin 1, ...) like distance_matrix.
    Empty origins or destinations returns the same shape with "elements":
    []. When the street graph (any per-pair extraction, in fallback mode)
    hit its size cap the response carries "truncated": true plus a note —
    a capped graph can present a reachable pair as unroutable, so the
    matrix says so instead of dressing the cap up as real disconnection.
    If every pair in the matrix is unroutable, the response also carries a
    top-level "note" saying so.
    """
    if mode not in MODE_CONFIG:
        raise UnsupportedMode(mode)
    for label, points in (("origins", origins), ("destinations", destinations)):
        for idx, point in enumerate(points):
            for value in point:
                if not _is_finite_number(value):
                    raise ValueError(f"{label}[{idx}]: lat and lon must be finite numbers")
    if not origins or not destinations:
        # No pairs to route; an empty matrix in the tool's own shape, never
        # a bare ValueError out of the geometry helpers' max() over an
        # empty pair sequence.
        return {
            "mode": mode,
            "elements": [],
            "durations_note": _TRAVEL_TIME_MATRIX_DURATIONS_NOTE,
        }

    outcome = _travel_time_matrix_shared_graph(origins, destinations, mode)
    if outcome is None:
        matrix, truncated = _travel_time_matrix_fallback(origins, destinations, mode)
        unroutable = sum(cell is None for row in matrix for cell in row)
    else:
        matrix, unroutable, truncated = outcome

    elements = []
    for oi, row in enumerate(matrix):
        for di, cell in enumerate(row):
            if cell is None:
                elements.append(
                    {
                        "origin_idx": oi,
                        "dest_idx": di,
                        "duration_min": None,
                        "distance_m": None,
                        "note": "unroutable",
                    }
                )
            else:
                seconds, distance_m = cell
                elements.append(
                    {
                        "origin_idx": oi,
                        "dest_idx": di,
                        "duration_min": round(seconds / 60.0, 2),
                        "distance_m": round(distance_m, 1),
                    }
                )

    result = {
        "mode": mode,
        "elements": elements,
        "durations_note": _TRAVEL_TIME_MATRIX_DURATIONS_NOTE,
    }
    notes = []
    if truncated:
        # Same honesty flag + wording family as route()/optimize_route():
        # a size-capped graph can miss the only connection between a pair,
        # so "unroutable" cells may reflect the cap, not real disconnection.
        result["truncated"] = True
        notes.append(
            "the street graph hit its size cap; this matrix may be suboptimal or incomplete"
        )
    total = len(origins) * len(destinations)
    if unroutable and unroutable == total:
        notes.append("no pair in this matrix could be routed")
    if notes:
        result["note"] = "; ".join(notes)
    return result
