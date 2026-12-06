"""Optional compiled accelerator for routing.py's two hot loops.

The `placeroot-native` extension (native/, built with maturin) provides the
street-graph segment loop of build_graph and the target Dijkstra of
_dijkstra_path_to_target. It is strictly optional: placeroot is pure Python
and `uvx placeroot` never needs it.

AVAILABLE is True only when the extension imports and PLACEROOT_NATIVE is not
"0". routing.py reads AVAILABLE at each call (not at import), so the pure
Python code is the fallback everywhere and tests can switch paths in-process.
"""

from __future__ import annotations

import os

_impl = None
if os.environ.get("PLACEROOT_NATIVE", "1") != "0":
    try:
        import placeroot_native as _impl  # type: ignore[import-not-found]
    except ImportError:
        _impl = None

AVAILABLE: bool = _impl is not None


def build_graph_arrays(rows: list, earth_radius_m: float) -> tuple:
    """Topology arrays for prepared segment rows; see native/src/lib.rs."""
    return _impl.build_graph_arrays(rows, earth_radius_m)


def csr(indptr: list, indices: list, weights: list, lengths: list):
    """A reusable CSR search object (placeroot_native.Csr)."""
    return _impl.Csr(indptr, indices, weights, lengths)


def fetch_sparse_parquet_slices(
    urls: list[str],
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    cache_dir: str,
    max_rg_bytes: int,
    columns: list[str] | None = None,
) -> list[str] | None:
    """Fetch intersecting Parquet row groups via HTTP/2 into sparse local files."""
    if _impl is None or not hasattr(_impl, "fetch_sparse_parquet_slices"):
        return None
    return _impl.fetch_sparse_parquet_slices(
        urls, xmin, ymin, xmax, ymax, cache_dir, max_rg_bytes, columns
    )


def pmtiles_query(
    url: str,
    root_bytes: bytes,
    layers: list[str],
    lat: float,
    lon: float,
    radius_m: float,
    point_in_poly_only: bool,
    cache_dir: str,
    name_filters: list[str] | None = None,
    cat_filters: list[str] | None = None,
) -> list[tuple] | None:
    """Query Overture PMTiles v3 over HTTP/2 using bundled root bytes."""
    if _impl is None or not hasattr(_impl, "pmtiles_query"):
        return None
    return _impl.pmtiles_query(
        url,
        root_bytes,
        layers,
        lat,
        lon,
        radius_m,
        point_in_poly_only,
        cache_dir,
        name_filters,
        cat_filters,
    )


def pmtiles_build_graph(
    url: str,
    root_bytes: bytes,
    lat: float,
    lon: float,
    radius_m: float,
    excluded_classes: list[str],
    mode: str,
    respects_oneway: bool,
    bake_time: bool,
    cache_dir: str,
    max_tiles: int = 100,
    max_segments: int = 200_000,
) -> tuple | None:
    """Build routing graph arrays directly from Overture transportation.pmtiles."""
    if _impl is None or not hasattr(_impl, "pmtiles_build_graph"):
        return None
    return _impl.pmtiles_build_graph(
        url,
        root_bytes,
        lat,
        lon,
        radius_m,
        excluded_classes,
        mode,
        respects_oneway,
        bake_time,
        cache_dir,
        max_tiles,
        max_segments,
    )


def pmtiles_isochrone(
    url: str,
    root_bytes: bytes,
    lat: float,
    lon: float,
    radius_m: float,
    excluded_classes: list[str],
    mode: str,
    respects_oneway: bool,
    bake_time: bool,
    max_seconds: float,
    dijkstra_speed: float,
    cache_dir: str,
    max_tiles: int = 400,
) -> tuple[int, int, float, list[tuple[float, float]], bool] | None:
    """Compute isochrone reached coordinates directly in Rust over transportation.pmtiles."""
    if _impl is None or not hasattr(_impl, "pmtiles_isochrone"):
        return None
    return _impl.pmtiles_isochrone(
        url,
        root_bytes,
        lat,
        lon,
        radius_m,
        excluded_classes,
        mode,
        respects_oneway,
        bake_time,
        max_seconds,
        dijkstra_speed,
        cache_dir,
        max_tiles,
    )


def pmtiles_route(
    url: str,
    root_bytes: bytes,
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
    cache_dir: str,
    max_tiles: int = 400,
    want_path: bool = False,
    want_shapes: bool = False,
) -> tuple[float, float, list[tuple[float, float, float]]] | None:
    """Compute shortest-path (duration_s, distance_m, path) in Rust over transportation.pmtiles."""
    if _impl is None or not hasattr(_impl, "pmtiles_route"):
        return None
    return _impl.pmtiles_route(
        url,
        root_bytes,
        from_lat,
        from_lon,
        to_lat,
        to_lon,
        radius_m,
        excluded_classes,
        mode,
        respects_oneway,
        bake_time,
        dijkstra_speed,
        want_path,
        want_shapes,
        cache_dir,
        max_tiles,
    )
