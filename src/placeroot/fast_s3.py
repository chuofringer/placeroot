"""Fast cold-path S3 Parquet row-group slicer backed by placeroot_native.

When the optional Rust extension is installed and a cold bbox-bounded query
targets the public Overture bucket, this module fetches only the intersecting
Parquet row groups over HTTP/2 (with footer caching and hedged retries against
S3 tail stalls) into local sparse Parquet files, then hands those local paths
to DuckDB's `read_parquet(...)`.

Strictly an optimization: any error, missing extension, non-public mirror,
antimeridian box, or oversized byte span (> PLACEROOT_FAST_S3_MAX_MB, default
64 MB) returns None and falls back to DuckDB's standard manifest-pruned scan.
"""

from __future__ import annotations

import logging
import os

from placeroot import db, manifest, native

logger = logging.getLogger(__name__)

DEFAULT_MAX_RG_MB = 24

# Per-theme top-level columns that PlaceRoot's queries actually read. Passing
# these to Rust lets s3_fast fetch ONLY those column chunks (leaving unused
# columns like places.geometry, version, or base metadata as 0-byte sparse
# holes — cutting wire traffic by 50-80%).
_THEME_COLUMNS: dict[str, list[str]] = {
    "places": [
        "id",
        "names",
        "taxonomy",
        "basic_category",
        "operating_status",
        "confidence",
        "bbox",
        "brand",
        "addresses",
        "websites",
        "phones",
        "socials",
        "sources",
    ],
    "buildings": [
        "id",
        "names",
        "class",
        "subtype",
        "height",
        "num_floors",
        "has_parts",
        "is_underground",
        "bbox",
        "geometry",
    ],
    "addresses": [
        "id",
        "country",
        "postcode",
        "street",
        "number",
        "unit",
        "address_levels",
        "bbox",
    ],
    "base_land_use": ["id", "names", "class", "subtype", "sources", "bbox", "geometry"],
    "base_land": ["id", "names", "class", "subtype", "sources", "bbox", "geometry"],
    "base_water": [
        "id",
        "names",
        "class",
        "subtype",
        "is_salt",
        "is_intermittent",
        "bbox",
        "geometry",
    ],
    "transportation": [
        "id",
        "subtype",
        "class",
        "connectors",
        "speed_limits",
        "access_restrictions",
        "names",
        "geometry",
        "bbox",
    ],
}

# Themes enabled by default (column-pruned HTTP/2 coalescing beats DuckDB's
# per-column S3 scan on compact and medium themes; divisions stays on DuckDB
# because country polygons can exceed 70 MB per row group).
_DEFAULT_THEMES = frozenset(
    {
        "places",
        "buildings",
        "addresses",
        "base_land_use",
        "base_land",
        "base_water",
    }
)


def enabled() -> bool:
    """True unless PLACEROOT_FAST_S3=0/false/off or placeroot_native is absent."""
    if not native.AVAILABLE:
        return False
    raw = os.environ.get("PLACEROOT_FAST_S3", "1").strip().lower()
    return raw not in ("0", "false", "off")


def _all_themes_enabled() -> bool:
    raw = os.environ.get("PLACEROOT_FAST_S3_ALL", "0").strip().lower()
    return raw in ("1", "true", "on", "yes")


def _max_rg_bytes() -> int:
    raw = os.environ.get("PLACEROOT_FAST_S3_MAX_MB", "").strip()
    try:
        mb = int(raw) if raw else DEFAULT_MAX_RG_MB
    except ValueError:
        mb = DEFAULT_MAX_RG_MB
    return max(1, mb) * 1024 * 1024


def sparse_source_sql(
    theme: str,
    upstream_glob: str,
    bbox: tuple[float, float, float, float] | None,
    cache_dir: str,
) -> str | None:
    """Return `read_parquet([local sparse slices])` SQL for a cold S3 scan, or None."""
    if not enabled() or bbox is None:
        return None
    if theme not in _DEFAULT_THEMES and not _all_themes_enabled():
        return None
    urls = manifest.pruned_urls(upstream_glob, bbox)
    if not urls or len(urls) > 4:
        return None
    xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    cols = _THEME_COLUMNS.get(theme)
    try:
        paths = native.fetch_sparse_parquet_slices(
            urls,
            xmin,
            ymin,
            xmax,
            ymax,
            cache_dir,
            _max_rg_bytes(),
            cols,
        )
    except Exception as e:  # noqa: BLE001 - strictly best-effort optimization
        logger.debug("fast_s3 fallback for %s: %s", upstream_glob, e)
        return None
    if not paths:
        return None
    joined = ", ".join(db._sql_str(p) for p in paths)
    return f"read_parquet([{joined}])"
