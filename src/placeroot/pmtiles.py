"""Fast cold-path spatial queries over Overture's official PMTiles v3 archives.

Uses bundled 3-16 KiB per-theme PMTiles headers + root directories
(`data/pmtiles-roots/<release>/<theme>.pmroot`) and `placeroot_native.pmtiles_query`
to resolve point-in-polygon and point-radius queries in 2 HTTP/2 RTTs (~350-550 ms
cold) with disk caching of leaf directories and MVT tiles.

Strictly an optimization: returns None (falling back to DuckDB/GeoParquet) when:
- `placeroot_native` is not installed or `PLACEROOT_PMTILES=0`
- the theme is pinned to a local fixture or custom mirror (`PLACEROOT_UPSTREAM_BASE`
  or `PLACEROOT_DATA_PATH*`)
- the active Overture release has no bundled `.pmroot`
- the query spans > 9 tiles or crosses the antimeridian, or any network error occurs.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from importlib import resources

from placeroot import cache, native, overture, release

logger = logging.getLogger(__name__)

_PMTILES_BASE = "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles"


def enabled() -> bool:
    """True iff placeroot_native is loaded and PLACEROOT_PMTILES is not disabled."""
    if not native.AVAILABLE:
        return False
    raw = os.environ.get("PLACEROOT_PMTILES", "1").strip().lower()
    return raw not in ("0", "false", "off")


def _can_use_public_pmtiles(theme: str, type_: str | None = None) -> tuple[str, bytes] | None:
    if not enabled() or not cache.enabled():
        return None
    if os.environ.get("PLACEROOT_UPSTREAM_BASE"):
        return None
    if overture.dataset_is_pinned(theme, type_ or theme):
        return None
    if not overture._upstream_glob(theme, type_ or theme).startswith("s3://"):
        return None
    active_release = release.resolve_release()
    root_bytes = _load_root(active_release, theme)
    if root_bytes is None:
        return None
    url = f"{_PMTILES_BASE}/{active_release}/{theme}.pmtiles"
    return url, root_bytes


@lru_cache(maxsize=16)
def _load_root(active_release: str, theme: str) -> bytes | None:
    try:
        path = (
            resources.files("placeroot")
            / "data"
            / "pmtiles-roots"
            / active_release
            / f"{theme}.pmroot"
        )
        return path.read_bytes()
    except (FileNotFoundError, OSError):
        return None


def parse_json_prop(val):
    """Parse a JSON-encoded MVT string property, returning None on absence/invalid."""
    if not isinstance(val, str) or not val:
        return None
    try:
        return json.loads(val)
    except ValueError:
        return None


def primary_name(props: dict) -> str | None:
    """Extract primary name from MVT properties (`@name` or JSON `names.primary`)."""
    n = props.get("@name")
    if isinstance(n, str) and n:
        return n
    names = parse_json_prop(props.get("names"))
    if isinstance(names, dict):
        p = names.get("primary")
        if isinstance(p, str) and p:
            return p
    return None


_TRANSIENT_HTTP_MARKERS = (
    "http send error:",
    "http body error:",
    "http status 5",
    "http status 429",
)


def _is_transient_http_error(exc: Exception) -> bool:
    """True only for transient HTTP transport / 5xx / 429 errors worth one retry."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_HTTP_MARKERS)


def query(
    theme: str,
    layers: list[str],
    lat: float,
    lon: float,
    radius_m: float = 0.0,
    *,
    point_in_poly_only: bool = False,
    type_: str | None = None,
    name_filters: list[str] | None = None,
    cat_filters: list[str] | None = None,
) -> list[tuple[str, float, float, float, float, dict]] | None:
    """Query Overture PMTiles for `(theme, layers)`, returning decoded features or None."""
    target = _can_use_public_pmtiles(theme, type_=type_)
    if target is None:
        return None
    url, root_bytes = target
    try:
        res = native.pmtiles_query(
            url,
            root_bytes,
            layers,
            float(lat),
            float(lon),
            float(radius_m),
            bool(point_in_poly_only),
            str(cache.cache_dir()),
            name_filters,
            cat_filters,
        )
        if res is not None:
            cache.note_auxiliary_cache_activity()
        return res
    except Exception as e:  # noqa: BLE001 - strictly best-effort fast path
        logger.debug("pmtiles fallback for %s/%s: %s", theme, layers, e)
        return None


def build_graph(
    lat: float,
    lon: float,
    radius_m: float,
    excluded_classes: list[str],
    mode: str,
    respects_oneway: bool,
    bake_time: bool,
    max_tiles: int = 100,
    max_segments: int = 200_000,
) -> tuple | None:
    """Build routing graph arrays directly from Overture transportation.pmtiles, or None."""
    target = _can_use_public_pmtiles("transportation", type_="segment")
    if target is None:
        return None
    url, root_bytes = target
    try:
        res = native.pmtiles_build_graph(
            url,
            root_bytes,
            float(lat),
            float(lon),
            float(radius_m),
            list(excluded_classes),
            mode,
            bool(respects_oneway),
            bool(bake_time),
            str(cache.cache_dir()),
            int(max_tiles),
            int(max_segments),
        )
        if res is not None:
            cache.note_auxiliary_cache_activity()
        return res
    except Exception as e:  # noqa: BLE001 - strictly best-effort fast path
        logger.debug("pmtiles build_graph fallback: %s", e)
        return None


def isochrone(
    lat: float,
    lon: float,
    radius_m: float,
    excluded_classes: list[str],
    mode: str,
    respects_oneway: bool,
    bake_time: bool,
    max_seconds: float,
    dijkstra_speed: float,
    max_tiles: int = 400,
) -> tuple[int, int, float, list[tuple[float, float]], bool] | None:
    """Compute isochrone reached (lat, lon) directly in Rust from transportation.pmtiles."""
    target = _can_use_public_pmtiles("transportation", type_="segment")
    if target is None:
        return None
    url, root_bytes = target
    for attempt in range(2):
        try:
            res = native.pmtiles_isochrone(
                url,
                root_bytes,
                float(lat),
                float(lon),
                float(radius_m),
                list(excluded_classes),
                mode,
                bool(respects_oneway),
                bool(bake_time),
                float(max_seconds),
                float(dijkstra_speed),
                str(cache.cache_dir()),
                int(max_tiles),
            )
            if res is not None:
                cache.note_auxiliary_cache_activity()
            return res
        except Exception as e:  # noqa: BLE001 - strictly best-effort fast path
            if attempt == 0 and _is_transient_http_error(e):
                import time

                time.sleep(0.15)
                continue
            logger.debug("pmtiles isochrone fallback: %s", e)
            return None
    return None


def route(
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    radius_m: float,
    excluded_classes: list[str],
    mode: str,
    respects_oneway: bool,
    bake_time: bool,
    dijkstra_speed: float,
    max_tiles: int = 400,
    want_path: bool = False,
    want_shapes: bool = False,
) -> tuple[float, float, list[tuple[float, float, float]]] | None:
    """Compute shortest-path (duration_s, distance_m, path) in Rust from transportation.pmtiles."""
    target = _can_use_public_pmtiles("transportation", type_="segment")
    if target is None:
        return None
    url, root_bytes = target
    for attempt in range(2):
        try:
            res = native.pmtiles_route(
                url,
                root_bytes,
                float(from_lat),
                float(from_lon),
                float(to_lat),
                float(to_lon),
                float(radius_m),
                list(excluded_classes),
                mode,
                bool(respects_oneway),
                bool(bake_time),
                float(dijkstra_speed),
                str(cache.cache_dir()),
                int(max_tiles),
                want_path=bool(want_path),
                want_shapes=bool(want_shapes),
            )
            if res is not None:
                cache.note_auxiliary_cache_activity()
            return res
        except Exception as e:  # noqa: BLE001 - strictly best-effort fast path
            if attempt == 0 and _is_transient_http_error(e):
                import time

                time.sleep(0.15)
                continue
            logger.debug("pmtiles route fallback: %s", e)
            return None
    return None
