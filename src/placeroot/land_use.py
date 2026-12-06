"""Point classification against Overture's base theme (issue #167).

The first PlaceRoot tool over theme=base. Two of its types answer "what is
this land used for / what covers it": type=land_use (residential,
commercial, industrial, park, ...) and type=land_cover (grass, forest,
water, ...). Both are polygon datasets read the same keyless DuckDB+S3
GeoParquet way every other theme is (overture._upstream_glob already
supports an arbitrary theme/type pair), so this needs no new infra — it's
buildings.py's structure (schema-probe/degrade, tile cache, bbox-prefilter-
then-ST_Contains) pointed at a different theme, twice (once per type).

Point-in-polygon, not radius search: land_use_at asks "what polygon
contains this exact point", the same shape as divisions.py's admin_lookup,
not buildings.py's "what's nearby". So this borrows admin_lookup's bbox
prefilter (bbox contains the point) + exact ST_Contains recipe rather than
buildings.py's bbox-around-a-radius + haversine recipe.

Overlap (Overture nests land_use polygons — a park inside a residential
parcel is normal, not a data error): every containing polygon is a
candidate, and the smallest-area one is returned as the most specific
answer, with a "note" set whenever more than one candidate existed so a
caller knows the pick was among several valid ones, not the only one.

Tile cache and a two-type theme: cache.py's tile cache is keyed by
(release, theme) plus a schema-fingerprint subdirectory it derives itself,
so passing plain THEME="base" for both land_use and land_cover would only
accidentally avoid a collision if their two schemas happen to hash
differently. Rather than depend on that coincidence, this module keys the
cache by a composite "base_land_use" / "base_land_cover" string (cache.py's
theme parameter is opaque — any string works) so the two types can never
land tile files in the same directory even if a future schema change made
their columns identical.

Correctness of the tile cache for point-in-polygon (the thing that would
silently break an answer if wrong): cache.py's per-tile materialization
query for tile T selects every row whose bbox *intersects* T's 1-degree
box (ensure_tile's WHERE clause), not rows wholly contained in T. The query
here asks for tile(s) covering a small bbox_around(lat, lon, radius) — at
POINT_QUERY_RADIUS_M that's normally exactly one 1-degree tile, the one
containing (lat, lon). Any polygon that contains (lat, lon) necessarily has
a bbox that also contains (lat, lon) (a shape's bbox always encloses the
shape), so that polygon's bbox intersects the point's tile regardless of
how large the polygon is — a country-sized forest polygon is still
selected into the single tile the query point falls in. So a large
containing polygon is never missed by the cache, no matter its extent;
what the cache tile boundary does affect is unrelated non-containing rows
near the tile's edge, which the exact ST_Contains test downstream discards
anyway.

Design rule: answers, not data — no geometry, no source_tags/wikidata in
the response. A None land_use/land_cover is a first-class answer (base-
theme coverage is OSM-derived and patchy outside cities), not an error;
mirrors divisions.admin_lookup's empty-chain stance.
"""

import logging
import math
from importlib import resources
from pathlib import Path

import duckdb

from placeroot import cache, db, geo, overture, release

logger = logging.getLogger(__name__)

THEME = "base"
# The bundled coarse land-cover grid's cell size (must match
# scripts/build_land_cover_grid.py). ~11km at the equator: land *cover* is
# a coarse fact — forest, urban, grassland — and this is the resolution at
# which a cold answer can be instant instead of bandwidth-bound.
GRID_DEG = 0.1

APPROXIMATE_LAND_COVER_NOTE = (
    "land_cover is approximate on this first visit to the area (bundled "
    "~11 km grid); once the area's map tiles are cached — they were just "
    "scheduled — repeat queries answer from exact polygons."
)

TYPE_LAND_USE = "land_use"
TYPE_LAND_COVER = "land_cover"

# names is only meaningful for land_use (land_cover rows aren't named
# individually); requesting it against land_cover's schema just degrades
# to None like any other missing column, so one shared list is enough.
REQUIRED_COLUMNS = ["id", "geometry", "bbox", "subtype", "class", "names"]
ESSENTIAL_COLUMNS = {"geometry", "bbox"}

# What land_cover actually carries: it has neither class nor names upstream
# (see the note above — those degrade to None there by design), so a schema
# watch on that type must expect only these. scripts/overture_canary.py reads
# this list; without it the canary would report the by-design absences as
# drift every week.
LAND_COVER_REQUIRED_COLUMNS = ["id", "geometry", "bbox", "subtype"]

# Small bbox around the query point — this is a point-in-polygon lookup,
# not a radius search, so the box only needs to be big enough that
# geo.bbox_around's degree math and floating point don't put the point
# outside its own box; it does NOT bound which polygons can match (see the
# module docstring's tile-cache correctness note — a large containing
# polygon is still found because its bbox necessarily overlaps this tile).
POINT_QUERY_RADIUS_M = 75.0

# How many containing candidates to pull back (ranked smallest-area first
# client-side — see _classify for why the SQL must not ORDER BY area). Only
# the first is ever returned; a second row existing is enough to know the
# point was ambiguous and flag it via "note". Generous because it bounds
# nesting depth at one point, which real data keeps in single digits.
_CANDIDATE_LIMIT = 32


def _ensure_spatial() -> None:
    """Load DuckDB's spatial extension on the shared connection, once.

    Thin wrapper over db.ensure_spatial() (mirrors buildings.py/divisions.py).
    """
    try:
        db.ensure_spatial()
    except duckdb.Error as e:
        raise overture.UpstreamUnavailable(f"could not load spatial extension: {e}") from e


def _geom_expr(upstream: str) -> str:
    """SQL expression yielding a GEOMETRY for the dataset's geometry column."""
    return geo.geom_expr(upstream)


def _cache_theme(type_: str) -> str:
    """Composite cache theme key, distinct per base-theme type — see module docstring.

    Underscore separator, not ':': cache.tile_path uses this string verbatim
    as a directory component, and ':' is illegal in a Windows path component
    (the mkdir would raise WinError 123 on the first cached query).
    """
    return f"{THEME}_{type_}"


def set_data_path(path: str | None, type_: str) -> None:
    """Point land_use/land_cover queries at path instead of live S3 (tests).

    type_ is required (unlike buildings.set_data_path's implicit single
    type) since this module queries two types under the same theme.
    """
    overture.set_data_path(path, theme=THEME, type_=type_)


def _upstream_glob(type_: str) -> str:
    return overture._upstream_glob(THEME, type_=type_)


def _check_schema(glob: str) -> list[str]:
    """Missing REQUIRED_COLUMNS for glob, raising SchemaDegraded if any are essential."""
    missing = overture.missing_columns(glob, REQUIRED_COLUMNS)
    essential_missing = [c for c in missing if c in ESSENTIAL_COLUMNS]
    if essential_missing:
        raise overture.SchemaDegraded(essential_missing)
    return missing


def degraded_fields() -> list[str]:
    """Non-essential REQUIRED_COLUMNS missing from either active base-theme dataset."""
    missing: set[str] = set()
    for type_ in (TYPE_LAND_USE, TYPE_LAND_COVER):
        missing.update(overture.missing_columns(_upstream_glob(type_), REQUIRED_COLUMNS))
    return sorted(c for c in missing if c not in ESSENTIAL_COLUMNS)


def _from_source(bbox: tuple[float, float, float, float], type_: str) -> str:
    """SQL FROM-clause source for a base-theme query: local cache tiles, or upstream.

    Mirrors buildings.py's own _from_source, keyed by _cache_theme(type_)
    rather than a bare theme string — see the module docstring.
    """
    upstream = _upstream_glob(type_)
    try:
        # Background materialization stays on (millisecond repeats and
        # issue-#5 cache-as-fallback both depend on tiles landing); the
        # fetches no longer race this query's own scan because every
        # background fetch now starts after BACKGROUND_FETCH_DELAY_S.
        return cache.source_sql(_cache_theme(type_), upstream, bbox)
    except duckdb.Error as e:
        raise overture.UpstreamUnavailable(str(e)) from e


def _bundled_grid_path() -> Path | None:
    """The wheel-bundled land-cover grid for the active release, or None."""
    try:
        p = (
            resources.files("placeroot")
            / "data"
            / "land-cover-grid"
            / f"{release.resolve_release()}.parquet"
        )
        return Path(str(p)) if p.is_file() else None
    except (OSError, TypeError):
        return None


def _grid_land_cover(lat: float, lon: float) -> dict | None:
    """Land cover at (lat, lon) from the bundled coarse grid, or None.

    None means "grid can't answer here" (unbundled release, pinned
    dataset, or genuinely no coverage cell) — the caller falls through to
    the exact polygon path. A hit is {"subtype": ..., "class": None},
    matching the exact path's shape for a dataset without a class column,
    plus the approximation the caller must note.
    """
    if overture.dataset_is_pinned("base", TYPE_LAND_COVER):
        return None
    grid = _bundled_grid_path()
    if grid is None:
        return None
    gx, gy = math.floor(lon / GRID_DEG), math.floor(lat / GRID_DEG)
    try:
        row = (
            db.new_connection()
            .execute(
                f"SELECT subtype FROM read_parquet('{grid}') WHERE gx = ? AND gy = ?",
                [gx, gy],
            )
            .fetchone()
        )
    except duckdb.Error as e:
        logger.warning("bundled land-cover grid read failed (using exact path): %s", e)
        return None
    if row is None:
        # Absent cell: the paint covers a superset of every polygon's
        # extent, so no cell genuinely means no land_cover here.
        return {}
    return {"subtype": row[0], "class": None}


def _land_cover_tiles_warm(lat: float, lon: float) -> bool:
    """Whether cached tiles already cover this point for the exact path."""
    if not cache.enabled():
        return False
    bbox = geo.bbox_around(lat, lon, POINT_QUERY_RADIUS_M)
    try:
        return bool(
            cache.cached_tile_paths_for_bbox(
                release.resolve_release(),
                _cache_theme(TYPE_LAND_COVER),
                _upstream_glob(TYPE_LAND_COVER),
                bbox,
            )
        )
    except duckdb.Error:
        return False


def _classify(
    lat: float,
    lon: float,
    type_: str,
    include_name: bool,
    con=None,
) -> tuple[dict | None, bool]:
    """Smallest-area polygon of type_ containing (lat, lon), and whether it was ambiguous.

    Returns (None, False) if no polygon contains the point — a valid
    answer, not an error. The bool is True iff more than one candidate
    polygon contained the point (real Overture data nests them), meaning
    the returned row was chosen over at least one other equally-valid
    match, smallest area first.
    """
    upstream = _upstream_glob(type_)
    missing = set(_check_schema(upstream))
    geom_expr = _geom_expr(upstream)

    subtype_expr = "NULL" if "subtype" in missing else "subtype"
    class_expr = "NULL" if "class" in missing else "class"
    name_expr = "NULL" if (not include_name or "names" in missing) else "names.primary"

    xmin, ymin, xmax, ymax = geo.bbox_around(lat, lon, POINT_QUERY_RADIUS_M)
    # Cheap row-group prefilter (bbox containing the point) before the exact,
    # expensive polygon test — same recipe as divisions.py's admin_lookup;
    # without it this is an ST_Contains scan over every polygon of this type
    # on Earth (divisions.py measured that at 10+ minutes live).
    bbox_prefilter = (
        "bbox.xmin <= $lon AND bbox.xmax >= $lon AND bbox.ymin <= $lat AND bbox.ymax >= $lat"
    )
    # No ORDER BY area in the SQL, deliberately: a TopN on a sort key
    # computed from geometry forces the parquet scan to produce geometry
    # eagerly for every row group, defeating late materialization — the
    # bbox prefilter stops pruning reads and a cold point query pays the
    # full geometry column (measured 18.5s vs 1.6s on 4 remote files).
    # Candidates at a single point are the polygon nesting depth (single
    # digits), so fetch them unordered and rank by area client-side.
    #
    # One row per id. A cache tile is a bbox-*intersection* materialization
    # (cache.ensure_tile), so a polygon crossing a tile edge is copied into
    # both tiles, and when the query point sits within POINT_QUERY_RADIUS_M
    # of that edge the source is a two-tile read that returns the polygon
    # twice — which read as "multiple overlapping polygons contain this
    # point" and set the ambiguity note for a lone match. The QUALIFY keeps
    # the first copy per id, in this same SELECT after the WHERE so the
    # bbox prefilter still reaches the scan's row-group statistics
    # (recreation._projection's recipe). With no id column there is
    # nothing to key on and no dedupe.
    dedupe = (
        "" if "id" in missing else "QUALIFY id IS NULL OR row_number() OVER (PARTITION BY id) = 1"
    )
    sql = f"""
        SELECT
            {subtype_expr} AS subtype,
            {class_expr}   AS class,
            {name_expr}    AS name,
            ST_Area({geom_expr}) AS area
        FROM {_from_source((xmin, ymin, xmax, ymax), type_)}
        WHERE {bbox_prefilter} AND ST_Contains({geom_expr}, ST_Point($lon, $lat))
        {dedupe}
        LIMIT {_CANDIDATE_LIMIT}
    """
    try:
        if con is not None:
            # A caller-supplied cursor of the shared instance: safe for
            # concurrent use without conn_lock (cursors are DuckDB's
            # documented multithreading unit) and shares the warm metadata
            # cache. land_use_at runs its two type lookups concurrently on
            # two of these — the themes are different files, so the reads
            # overlap instead of summing (~30s -> max of the two, cold).
            rows = con.execute(sql, {"lat": lat, "lon": lon}).fetchall()
        else:
            with db.read_conn() as rc:
                rows = rc.execute(sql, {"lat": lat, "lon": lon}).fetchall()
    except duckdb.Error as e:
        raise overture.UpstreamUnavailable(str(e)) from e

    if not rows:
        return None, False

    rows.sort(key=lambda r: r[3])
    subtype, class_, name, _area = rows[0]
    result = {"subtype": subtype, "class": class_}
    if include_name:
        result["name"] = name
    return result, len(rows) > 1


def land_use_at(lat: float, lon: float) -> dict:
    """Land use and land cover classification at a point, no geometry.

    Returns {"lat", "lon", "land_use": {"subtype", "class", "name"} or None,
    "land_cover": {"subtype", "class"} or None, "note": ... (only present
    when an overlap was resolved)}. A None value for either field means no
    polygon of that type covers the point in the active dataset — coverage
    is OSM-derived and patchy outside well-mapped cities, so this is a
    common, valid answer, not an error (mirrors admin_lookup's empty-chain
    stance).

    When more than one polygon of a type contains the point (Overture nests
    land_use polygons — e.g. a park inside a residential parcel), the
    smallest-area / most specific one is returned and "note" flags that the
    pick was made among overlapping candidates rather than a lone match.

    Raises SchemaDegraded if geometry or bbox is missing from either active
    base-theme dataset (no way to test containment at all), or
    UpstreamUnavailable if a remote scan (or the one-time spatial extension
    load) fails. Non-essential columns (subtype, class, names) missing from
    a dataset come back as None in their field rather than failing — see
    degraded_fields().
    """
    from placeroot import pmtiles

    # PMTiles fast path: single Z13 base tile answers both land_use and
    # land_cover point-in-polygon in ~250 ms cold without LOAD spatial.
    if not overture.dataset_is_pinned(THEME, TYPE_LAND_USE) and not overture.dataset_is_pinned(
        THEME, TYPE_LAND_COVER
    ):
        pm_feats = pmtiles.query(
            THEME,
            ["land_use", "land_cover"],
            lat,
            lon,
            0.0,
            point_in_poly_only=True,
            type_=TYPE_LAND_USE,
        )
        if pm_feats is not None:
            lu_rows = sorted(
                [f for f in pm_feats if f[0] == "land_use"],
                key=lambda f: f[4],
            )
            lc_rows = sorted(
                [f for f in pm_feats if f[0] == "land_cover"],
                key=lambda f: f[4],
            )
            land_use = None
            if lu_rows:
                props = lu_rows[0][5]
                land_use = {
                    "subtype": props.get("subtype"),
                    "class": props.get("class"),
                    "name": pmtiles.primary_name(props),
                }
            land_cover = None
            if lc_rows:
                props = lc_rows[0][5]
                land_cover = {
                    "subtype": props.get("subtype"),
                    "class": props.get("class"),
                }
            result = {"lat": lat, "lon": lon, "land_use": land_use, "land_cover": land_cover}
            notes = []
            if len(lu_rows) > 1:
                notes.append(
                    "multiple overlapping land_use polygons contain this point; "
                    "returning the smallest/most specific"
                )
            if len(lc_rows) > 1:
                notes.append(
                    "multiple overlapping land_cover polygons contain this point; "
                    "returning the smallest/most specific"
                )
            if notes:
                result["note"] = " ".join(notes)
            return result

    _ensure_spatial()
    # The two types are different datasets; run them concurrently on
    # cursors of the shared instance so a cold call costs the slower of
    # the two reads, not their sum (land_cover carries continent-scale
    # multipolygons and dominates).
    from concurrent.futures import ThreadPoolExecutor

    grid_cover = None
    # cache.enabled() gates the grid, not just the warm check: with caching
    # off there are no tiles to converge to, so the grid would answer
    # approximately *forever* while its note promised exact polygons on
    # repeat — a cache-off operator keeps the old exact (slow) path instead.
    if cache.enabled() and not _land_cover_tiles_warm(lat, lon):
        # Cold area: the exact land_cover path is bandwidth-bound
        # (continent-scale multipolygons), so the bundled coarse grid
        # answers instantly, flagged approximate below.
        grid_cover = _grid_land_cover(lat, lon)
        if grid_cover is not None:
            # The grid short-circuits the exact scan, so schedule this
            # area's land_cover tiles ourselves — that is what converges
            # a repeat query from "approximate" to exact polygons.
            try:
                cache.source_sql(
                    _cache_theme(TYPE_LAND_COVER),
                    _upstream_glob(TYPE_LAND_COVER),
                    geo.bbox_around(lat, lon, POINT_QUERY_RADIUS_M),
                )
            except duckdb.Error:
                pass  # scheduling is an optimization; the grid already answered

    with ThreadPoolExecutor(max_workers=2) as pool:
        lu_f = pool.submit(_classify, lat, lon, TYPE_LAND_USE, True, db.new_connection())
        if grid_cover is None:
            lc_f = pool.submit(_classify, lat, lon, TYPE_LAND_COVER, False, db.new_connection())
        land_use, lu_ambiguous = lu_f.result()
        if grid_cover is None:
            land_cover, lc_ambiguous = lc_f.result()
        else:
            land_cover = grid_cover or None
            lc_ambiguous = False

    result = {"lat": lat, "lon": lon, "land_use": land_use, "land_cover": land_cover}
    notes = []
    if grid_cover:
        notes.append(APPROXIMATE_LAND_COVER_NOTE)
    if lu_ambiguous:
        notes.append(
            "multiple overlapping land_use polygons contain this point; "
            "returning the smallest/most specific"
        )
    if lc_ambiguous:
        notes.append(
            "multiple overlapping land_cover polygons contain this point; "
            "returning the smallest/most specific"
        )
    if notes:
        result["note"] = " ".join(notes)
    return result
