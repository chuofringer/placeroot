"""Unit tests for cold-query optimizations (recreation pruning, WKB routing, fast_s3)."""

from __future__ import annotations

import struct

import pytest

from placeroot import fast_s3, native, recreation, routing


def test_recreation_matching_types_skips_non_recreation_categories():
    assert recreation.matching_types(category="coffee_shop") == ()
    assert recreation.matching_types(category="pharmacy") == ()
    assert recreation.matching_types(categories=["bakery", "supermarket"]) == ()


def test_recreation_matching_types_narrows_to_matching_base_type():
    assert recreation.matching_types(category="playground") == ("land_use",)
    assert recreation.matching_types(category="beach") == ("land",)
    assert set(recreation.matching_types(categories=["playground", "beach"])) == {
        "land_use",
        "land",
    }
    assert set(recreation.matching_types()) == set(recreation.SOURCES.keys())


def test_recreation_matching_types_skips_null_attribute_filters():
    assert recreation.matching_types(min_confidence=0.5) == ()
    assert recreation.matching_types(operating_status="in business") == ()
    assert recreation.matching_types(brand="Starbucks") == ()
    assert recreation.matching_types(has_website=True) == ()
    assert recreation.matching_types(has_phone=True) == ()


def test_parse_linestring_wkb_matches_wkt():
    # Little-endian WKB LineString with 3 points
    pts = [(-122.4194, 37.7749), (-122.4184, 37.7759), (-122.4174, 37.7769)]
    wkb = struct.pack("<BII", 1, 2, len(pts)) + b"".join(struct.pack("<dd", x, y) for x, y in pts)
    parsed = routing._parse_linestring_wkt(wkb)
    assert parsed == pts

    # EWKB with SRID 4326
    ewkb = struct.pack("<BIII", 1, 0x20000002, 4326, len(pts)) + b"".join(
        struct.pack("<dd", x, y) for x, y in pts
    )
    assert routing._parse_linestring_wkt(ewkb) == pts


def test_parse_linestring_wkb_rejects_non_linestring():
    # WKB Point (type 1)
    point_wkb = struct.pack("<BIdd", 1, 1, 0.0, 0.0)
    with pytest.raises(ValueError):
        routing._parse_linestring_wkb(point_wkb)


def test_native_build_graph_arrays_accepts_wkb_bytes():
    if not native.AVAILABLE:
        pytest.skip("placeroot_native not installed")
    pts = [(-122.4194, 37.7749), (-122.4184, 37.7759)]
    wkb = struct.pack("<BII", 1, 2, len(pts)) + b"".join(struct.pack("<dd", x, y) for x, y in pts)
    wkt = f"LINESTRING ({pts[0][0]} {pts[0][1]}, {pts[1][0]} {pts[1][1]})"
    conns = [{"at": 0.0, "connector_id": "a"}, {"at": 1.0, "connector_id": "b"}]
    res_wkb = native.build_graph_arrays([(wkb, conns, True, True, 1.0)], routing.EARTH_RADIUS_M)
    res_wkt = native.build_graph_arrays([(wkt, conns, True, True, 1.0)], routing.EARTH_RADIUS_M)
    assert res_wkb == res_wkt


def test_fast_s3_respects_env_disable_and_non_public_glob(monkeypatch, tmp_path):
    monkeypatch.setenv("PLACEROOT_FAST_S3", "0")
    assert fast_s3.enabled() is False
    assert (
        fast_s3.sparse_source_sql(
            "places",
            "s3://overturemaps-us-west-2/release/2026-11-18.0/theme=places/type=place/*",
            (139.69, 35.65, 139.71, 35.67),
            str(tmp_path),
        )
        is None
    )
    monkeypatch.setenv("PLACEROOT_FAST_S3", "1")
    # Local / non-public glob returns None without touching network
    assert (
        fast_s3.sparse_source_sql(
            "places",
            str(tmp_path / "*.parquet"),
            (139.69, 35.65, 139.71, 35.67),
            str(tmp_path),
        )
        is None
    )
    # Non-default theme (divisions) returns None unless PLACEROOT_FAST_S3_ALL=1
    assert (
        fast_s3.sparse_source_sql(
            "divisions",
            "s3://overturemaps-us-west-2/release/2026-11-18.0/theme=divisions/type=division_area/*",
            (-0.15, 51.49, -0.10, 51.52),
            str(tmp_path),
        )
        is None
    )


def test_pmtiles_gating_and_helpers(monkeypatch, tmp_path):
    from placeroot import overture, pmtiles

    # Env disable
    monkeypatch.setenv("PLACEROOT_PMTILES", "0")
    assert pmtiles.enabled() is False
    assert pmtiles.query("places", ["place"], 35.6595, 139.7004, 500.0) is None

    # Pinned local fixture disables PMTiles cleanly
    monkeypatch.setenv("PLACEROOT_PMTILES", "1")
    overture.set_data_path(str(tmp_path / "places.parquet"), theme="places")
    try:
        assert pmtiles.query("places", ["place"], 35.6595, 139.7004, 500.0, type_="place") is None
    finally:
        overture.set_data_path(None, theme="places")

    # Custom upstream base disables PMTiles cleanly
    monkeypatch.setenv("PLACEROOT_UPSTREAM_BASE", "https://example.invalid/mirror")
    assert pmtiles.query("places", ["place"], 35.6595, 139.7004, 500.0, type_="place") is None
    monkeypatch.delenv("PLACEROOT_UPSTREAM_BASE")

    # Property helpers
    assert pmtiles.parse_json_prop('{"primary": "cafe"}') == {"primary": "cafe"}
    assert pmtiles.parse_json_prop("not-json") is None
    assert pmtiles.parse_json_prop(None) is None
    assert pmtiles.primary_name({"@name": "Blue Bottle"}) == "Blue Bottle"
    assert pmtiles.primary_name({"names": '{"primary": "Sightglass"}'}) == "Sightglass"
    assert pmtiles.primary_name({}) is None

    # Bundled PMTiles root directories exist for the active release
    for theme in ("places", "buildings", "base", "divisions"):
        root = pmtiles._load_root("2026-11-18.0", theme)
        assert root is not None and root[:7] == b"PMTiles"

    # Transient HTTP retry filter only matches transient transport / 5xx / 429 errors
    assert pmtiles._is_transient_http_error(RuntimeError("http send error: connection reset"))
    assert pmtiles._is_transient_http_error(RuntimeError("http body error: unexpected eof"))
    assert pmtiles._is_transient_http_error(RuntimeError("http status 503 Service Unavailable"))
    assert pmtiles._is_transient_http_error(RuntimeError("http status 429 Too Many Requests"))
    assert not pmtiles._is_transient_http_error(RuntimeError("http status 404 Not Found"))
    assert not pmtiles._is_transient_http_error(RuntimeError("invalid pmroot bytes"))
    assert not pmtiles._is_transient_http_error(RuntimeError("failed for https://example.com"))


def test_cache_eviction_bounds_pmtiles_rg_slices_and_footers(monkeypatch, tmp_path):
    """pmtiles/, rg_slices/, footers/, and pmtiles-roots/ are evicted under cache max MB."""
    import os
    import time

    from placeroot import cache

    monkeypatch.setenv("PLACEROOT_CACHE", "on")
    monkeypatch.setenv("PLACEROOT_CACHE_DIR", str(tmp_path))
    # Cap at 50 KiB
    monkeypatch.setenv("PLACEROOT_CACHE_MAX_MB", str(50 / 1024))

    # Support table must remain exempt from LRU eviction (#230)
    support_table = tmp_path / "geocode-divisions" / "table.parquet"
    support_table.parent.mkdir(parents=True, exist_ok=True)
    support_table.write_bytes(b"X" * 40_000)

    # Create oldest -> newest files across all native cache subdirs
    old_mvt = tmp_path / "pmtiles" / "abcd" / "t_14_1_1.mvt"
    old_leaf = tmp_path / "pmtiles" / "abcd" / "leaf_0_100.bin"
    old_slice = tmp_path / "rg_slices" / "file_slice.parquet"
    old_footer = tmp_path / "footers" / "file.meta"
    new_mvt = tmp_path / "pmtiles" / "abcd" / "t_14_2_2.mvt"

    base_t = time.time() - 1000
    for idx, p in enumerate((old_mvt, old_leaf, old_slice, old_footer, new_mvt)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"A" * 20_000)
        os.utime(p, (base_t + idx * 10, base_t + idx * 10))

    # In-progress temp file must never be touched
    tmp_file = tmp_path / "pmtiles" / "abcd" / "t_14_3_3.mvt.123.tmp"
    tmp_file.write_bytes(b"T" * 10_000)

    cache.note_auxiliary_cache_activity(force=True)

    # Support table and temp file untouched; oldest auxiliary files evicted to <= 50 KiB
    assert support_table.exists()
    assert tmp_file.exists()
    assert new_mvt.exists()
    assert not old_mvt.exists()
    assert not old_leaf.exists()
    assert not old_slice.exists()
    remaining_bytes = sum(
        p.stat().st_size for p in (old_mvt, old_leaf, old_slice, old_footer, new_mvt) if p.exists()
    )
    assert remaining_bytes <= 50 * 1024
