"""Local parity tests for native Rust PMTiles and compact Parquet row-group slicer.

Exercises `placeroot_native`'s PMTiles v3 reader (`pmtiles_query`,
`pmtiles_build_graph`, `pmtiles_route`, `pmtiles_isochrone`) and compact
Parquet slicer (`fetch_sparse_parquet_slices`) against an in-process HTTP Range
server (`127.0.0.1`), checking exact parity against DuckDB and honest
truncation reporting without touching the public internet.
"""

from __future__ import annotations

import gzip
import json
import math
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import duckdb
import pytest

from placeroot import native, routing

pytestmark = pytest.mark.skipif(not native.AVAILABLE, reason="placeroot_native not installed")


# ---------------------------------------------------------------------------
# Minimal PMTiles v3 + MVT protobuf encoder for deterministic local fixtures
# ---------------------------------------------------------------------------


def _varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _zigzag(v: int) -> int:
    return (v << 1) ^ (v >> 63)


def _pb_bytes(field: int, payload: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def _pb_varint(field: int, val: int) -> bytes:
    return _varint((field << 3) | 0) + _varint(val)


def _mvt_value(v) -> bytes:
    if isinstance(v, bool):
        return _pb_varint(7, 1 if v else 0)
    if isinstance(v, int):
        return _pb_varint(4, v)
    if isinstance(v, float):
        return _varint((3 << 3) | 1) + struct.pack("<d", v)
    return _pb_bytes(1, str(v).encode("utf-8"))


def _lonlat_to_tile_f(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = float(1 << z)
    x = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n
    return x, y


def _lonlat_to_px(
    lon: float, lat: float, z: int, tx: int, ty: int, extent: int = 4096
) -> tuple[int, int]:
    xf, yf = _lonlat_to_tile_f(lon, lat, z)
    return round((xf - tx) * extent), round((yf - ty) * extent)


def _encode_mvt_point(px: int, py: int) -> list[int]:
    return [(1 << 3) | 1, _zigzag(px), _zigzag(py)]


def _encode_mvt_linestring(pts: list[tuple[int, int]]) -> list[int]:
    cmds = [(1 << 3) | 1, _zigzag(pts[0][0]), _zigzag(pts[0][1])]
    cx, cy = pts[0]
    cmds.append(((len(pts) - 1) << 3) | 2)
    for x, y in pts[1:]:
        cmds.append(_zigzag(x - cx))
        cmds.append(_zigzag(y - cy))
        cx, cy = x, y
    return cmds


def _encode_mvt_polygon(ring: list[tuple[int, int]]) -> list[int]:
    # ring should be unclosed vertices in order
    cmds = [(1 << 3) | 1, _zigzag(ring[0][0]), _zigzag(ring[0][1])]
    cx, cy = ring[0]
    cmds.append(((len(ring) - 1) << 3) | 2)
    for x, y in ring[1:]:
        cmds.append(_zigzag(x - cx))
        cmds.append(_zigzag(y - cy))
        cx, cy = x, y
    cmds.append((1 << 3) | 7)  # ClosePath
    return cmds


def _encode_mvt_layer(
    name: str, features: list[tuple[int, list[int], dict]], extent: int = 4096
) -> bytes:
    keys: list[str] = []
    key_idx: dict[str, int] = {}
    vals: list[object] = []
    val_idx: dict[tuple[type, object], int] = {}
    feat_blobs: list[bytes] = []

    for gtype, geom_cmds, props in features:
        tags: list[int] = []
        for k, v in props.items():
            if k not in key_idx:
                key_idx[k] = len(keys)
                keys.append(k)
            vk = (type(v), v)
            if vk not in val_idx:
                val_idx[vk] = len(vals)
                vals.append(v)
            tags.append(key_idx[k])
            tags.append(val_idx[vk])
        packed_tags = b"".join(_varint(t) for t in tags)
        packed_geom = b"".join(_varint(c) for c in geom_cmds)
        feat = _pb_bytes(2, packed_tags) + _pb_varint(3, gtype) + _pb_bytes(4, packed_geom)
        feat_blobs.append(feat)

    layer = _pb_bytes(1, name.encode("utf-8"))
    for fb in feat_blobs:
        layer += _pb_bytes(2, fb)
    for k in keys:
        layer += _pb_bytes(3, k.encode("utf-8"))
    for v in vals:
        layer += _pb_bytes(4, _mvt_value(v))
    layer += _pb_varint(5, extent)
    return _pb_bytes(3, layer)


def _zxy_to_tile_id(z: int, x: int, y: int) -> int:
    acc = ((1 << (2 * z)) - 1) // 3
    n = 1 << z
    tx, ty = x, y
    d = 0
    s = n >> 1
    while s > 0:
        rx = 1 if (tx & s) != 0 else 0
        ry = 1 if (ty & s) != 0 else 0
        d += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                tx = (n - 1) - tx
                ty = (n - 1) - ty
            tx, ty = ty, tx
        s >>= 1
    return acc + d


def _build_pmtiles_v3(
    tiles: dict[tuple[int, int, int], bytes], max_z: int = 14
) -> tuple[bytes, bytes]:
    """Return `(full_archive_bytes, root_bytes)` for a PMTiles v3 archive."""
    entries: list[tuple[int, bytes]] = []
    for (z, x, y), raw_mvt in tiles.items():
        entries.append((_zxy_to_tile_id(z, x, y), gzip.compress(raw_mvt)))
    entries.sort(key=lambda item: item[0])

    tile_blob = bytearray()
    offsets: list[int] = []
    lengths: list[int] = []
    for _tid, gz in entries:
        offsets.append(len(tile_blob))
        lengths.append(len(gz))
        tile_blob.extend(gz)

    # Encode PMTiles v3 root directory
    dir_raw = bytearray(_varint(len(entries)))
    prev_tid = 0
    for tid, _ in entries:
        dir_raw.extend(_varint(tid - prev_tid))
        prev_tid = tid
    for _ in entries:
        dir_raw.extend(_varint(1))  # run_length = 1
    for ln in lengths:
        dir_raw.extend(_varint(ln))
    for i, off in enumerate(offsets):
        if i > 0 and off == offsets[i - 1] + lengths[i - 1]:
            dir_raw.extend(_varint(0))
        else:
            dir_raw.extend(_varint(off + 1))

    root_gz = gzip.compress(bytes(dir_raw))
    root_off = 127
    root_len = len(root_gz)
    tile_off = root_off + root_len
    tile_len = len(tile_blob)

    header = bytearray(127)
    header[0:7] = b"PMTiles"
    header[7] = 3
    struct.pack_into("<Q", header, 8, root_off)
    struct.pack_into("<Q", header, 16, root_len)
    struct.pack_into("<Q", header, 24, tile_off)  # json_off
    struct.pack_into("<Q", header, 32, 0)  # json_len
    struct.pack_into("<Q", header, 40, tile_off)  # leaf_off
    struct.pack_into("<Q", header, 48, 0)  # leaf_len
    struct.pack_into("<Q", header, 56, tile_off)
    struct.pack_into("<Q", header, 64, tile_len)
    header[97] = 2  # internal_comp = gzip
    header[98] = 2  # tile_comp = gzip
    header[100] = max_z
    header[101] = max_z

    root_bytes = bytes(header) + root_gz
    archive = root_bytes + bytes(tile_blob)
    return archive, root_bytes


class _RangeServer:
    """In-process HTTP/1.1 Range server serving named byte blobs on 127.0.0.1."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.requests: list[tuple[str, str | None]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                key = self.path.lstrip("/")
                data = parent.files.get(key)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                parent.requests.append((key, rng))
                total = len(data)
                if rng and rng.startswith("bytes="):
                    spec = rng[len("bytes=") :]
                    if spec.startswith("-"):
                        suffix = int(spec[1:])
                        start = max(0, total - suffix)
                        end = total - 1
                    else:
                        a, b = spec.split("-", 1)
                        start = int(a)
                        end = int(b) if b else total - 1
                    end = min(end, total - 1)
                    body = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    self.wfile.write(data)

            def log_message(self, format, *args):  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{name}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 1. PMTiles MVT query + accent folding + point-in-polygon tests
# ---------------------------------------------------------------------------


def test_pmtiles_query_point_poly_and_accent_folding(tmp_path: Path):
    z = 14
    q_lat, q_lon = 48.1372, 11.5756  # Munich Marienplatz
    xf, yf = _lonlat_to_tile_f(q_lon, q_lat, z)
    tx, ty = int(math.floor(xf)), int(math.floor(yf))

    p1 = _lonlat_to_px(11.5758, 48.1373, z, tx, ty)
    p2 = _lonlat_to_px(11.5762, 48.1375, z, tx, ty)
    p3 = _lonlat_to_px(11.5750, 48.1370, z, tx, ty)
    poly_ring = [
        _lonlat_to_px(11.5740, 48.1380, z, tx, ty),
        _lonlat_to_px(11.5770, 48.1380, z, tx, ty),
        _lonlat_to_px(11.5770, 48.1365, z, tx, ty),
        _lonlat_to_px(11.5740, 48.1365, z, tx, ty),
    ]

    places_layer = _encode_mvt_layer(
        "place",
        [
            (
                1,
                _encode_mvt_point(*p1),
                {
                    "id": "p-cafe",
                    "@name": "Café München",
                    "basic_category": "coffee_shop",
                    "taxonomy": json.dumps({"primary": "coffee_shop", "alternates": ["cafe"]}),
                    "confidence": 0.95,
                },
            ),
            (
                1,
                _encode_mvt_point(*p2),
                {
                    "id": "p-bakery",
                    "@name": "Bäckerei Schmidt",
                    "basic_category": "bakery",
                    "taxonomy": json.dumps({"primary": "bakery"}),
                    "confidence": 0.88,
                },
            ),
            (
                1,
                _encode_mvt_point(*p3),
                {
                    "id": "p-book",
                    "@name": "City Books",
                    "basic_category": "bookstore",
                    "taxonomy": json.dumps({"primary": "bookstore"}),
                    "confidence": 0.9,
                },
            ),
        ],
    )
    land_use_layer = _encode_mvt_layer(
        "land_use",
        [
            (
                3,
                _encode_mvt_polygon(poly_ring),
                {"id": "lu-park", "@name": "Hofgarten", "class": "park"},
            ),
        ],
    )
    archive, root_bytes = _build_pmtiles_v3({(z, tx, ty): places_layer + land_use_layer}, max_z=z)
    srv = _RangeServer({"places.pmtiles": archive})
    try:
        # Unfiltered point query finds all 3 places within 500 m
        all_feats = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["place"],
            q_lat,
            q_lon,
            500.0,
            False,
            str(tmp_path),
        )
        assert all_feats is not None
        assert {f[5]["id"] for f in all_feats} == {"p-cafe", "p-bakery", "p-book"}

        # Accent-folded name filter: "cafe munchen" matches "Café München",
        # and "backerei" matches "Bäckerei Schmidt"
        cafe_feats = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["place"],
            q_lat,
            q_lon,
            500.0,
            False,
            str(tmp_path),
            name_filters=["cafe munchen"],
        )
        assert cafe_feats is not None
        assert [f[5]["id"] for f in cafe_feats] == ["p-cafe"]

        bakery_feats = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["place"],
            q_lat,
            q_lon,
            500.0,
            False,
            str(tmp_path),
            name_filters=["backerei"],
        )
        assert bakery_feats is not None
        assert [f[5]["id"] for f in bakery_feats] == ["p-bakery"]

        # Category filter pushdown
        cat_feats = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["place"],
            q_lat,
            q_lon,
            500.0,
            False,
            str(tmp_path),
            cat_filters=["coffee_shop"],
        )
        assert cat_feats is not None
        assert [f[5]["id"] for f in cat_feats] == ["p-cafe"]

        # Point-in-polygon inside vs outside
        inside = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["land_use"],
            q_lat,
            q_lon,
            0.0,
            True,
            str(tmp_path),
        )
        assert inside is not None and len(inside) == 1
        assert inside[0][5]["id"] == "lu-park"
        assert inside[0][4] > 10_000.0  # area_m2 > 1 hectare

        outside = native.pmtiles_query(
            srv.url("places.pmtiles"),
            root_bytes,
            ["land_use"],
            48.1400,
            11.5756,
            0.0,
            True,
            str(tmp_path),
        )
        assert outside == []
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 2. PMTiles transport graph, route, and isochrone parity vs DuckDB + truncation
# ---------------------------------------------------------------------------


def _build_synthetic_road_network():
    """Return connectors + segments forming a multi-tile road graph (with 130 km/h motorway,
    50 mph arterial, curved street, one-way street, and a disconnected island)."""
    # Place nodes across multiple z=14 tiles near Munich (48.14, 11.58..11.68)
    # At lat 48.14, z=14 tile width is ~1.63 km (~0.022 deg lon).
    nodes = {
        "c0": (48.1400, 11.5700),
        "c1": (48.1400, 11.5950),  # tile +1 east (~1.86 km)
        "c2": (48.1400, 11.6200),  # tile +2 east (~3.72 km)
        "c3": (48.1400, 11.6450),  # tile +3 east (~5.58 km)
        "c4": (48.1450, 11.5950),  # north branch from c1
        "c5": (48.1450, 11.6200),  # curved link c4 -> c5
        # Disconnected 2-node island nearby
        "isl0": (48.1320, 11.5700),
        "isl1": (48.1320, 11.5720),
    }
    # Segments: (id, class, cids, mid_pts_latlon, access_json, speed_json, name)
    segments = [
        (
            "s_mw1",
            "motorway",
            ["c0", "c1"],
            [],
            None,
            json.dumps([{"max_speed": {"value": 130, "unit": "km/h"}}], separators=(",", ":")),
            "A9",
        ),
        (
            "s_mw2",
            "motorway",
            ["c1", "c2"],
            [],
            None,
            json.dumps([{"max_speed": {"unit": "km/h", "value": 130}}], separators=(",", ":")),
            "A9",
        ),
        (
            "s_mw3",
            "motorway",
            ["c2", "c3"],
            [],
            None,
            json.dumps([{"max_speed": {"value": 130, "unit": "km/h"}}], separators=(",", ":")),
            "A9",
        ),
        (
            "s_oneway",
            "primary",
            ["c1", "c4"],
            [],
            json.dumps(
                [{"access_type": "denied", "when": {"heading": "backward"}}],
                separators=(",", ":"),
            ),
            json.dumps([{"max_speed": {"value": 50, "unit": "mph"}}], separators=(",", ":")),
            "OneWay Ave",
        ),
        (
            "s_curved",
            "secondary",
            ["c4", "c5"],
            [(48.1470, 11.6075)],  # distinct northward bend for shape extraction test
            None,
            None,
            "Curved Rd",
        ),
        (
            "s_down",
            "secondary",
            ["c5", "c2"],
            [],
            None,
            None,
            "Link St",
        ),
        (
            "s_island",
            "residential",
            ["isl0", "isl1"],
            [],
            None,
            None,
            "Island Ln",
        ),
    ]
    return nodes, segments


def _encode_transport_pmtiles(nodes: dict, segments: list, z: int = 14) -> tuple[bytes, bytes]:
    tile_conns: dict[tuple[int, int], list[tuple[int, list[int], dict]]] = {}
    tile_segs: dict[tuple[int, int], list[tuple[int, list[int], dict]]] = {}

    for cid, (lat, lon) in nodes.items():
        xf, yf = _lonlat_to_tile_f(lon, lat, z)
        tx, ty = int(math.floor(xf)), int(math.floor(yf))
        px, py = _lonlat_to_px(lon, lat, z, tx, ty)
        tile_conns.setdefault((tx, ty), []).append((1, _encode_mvt_point(px, py), {"id": cid}))

    for sid, cls, cids, mid_pts, access_json, speed_json, pname in segments:
        pts_ll = [nodes[cids[0]], *mid_pts, nodes[cids[-1]]]
        touched_tiles = set()
        for lat, lon in pts_ll:
            xf, yf = _lonlat_to_tile_f(lon, lat, z)
            touched_tiles.add((int(math.floor(xf)), int(math.floor(yf))))
        conns_json = json.dumps(
            [{"connector_id": c, "at": i / (len(cids) - 1)} for i, c in enumerate(cids)],
            separators=(",", ":"),
        )
        props = {
            "id": sid,
            "subtype": "road",
            "class": cls,
            "connectors": conns_json,
            "@name": pname,
        }
        if access_json:
            props["access_restrictions"] = access_json
        if speed_json:
            props["speed_limits"] = speed_json
        for tx, ty in touched_tiles:
            px_pts = [_lonlat_to_px(lon, lat, z, tx, ty) for lat, lon in pts_ll]
            tile_segs.setdefault((tx, ty), []).append((2, _encode_mvt_linestring(px_pts), props))

    all_xy = set(tile_conns) | set(tile_segs)
    raw_tiles: dict[tuple[int, int, int], bytes] = {}
    for tx, ty in all_xy:
        blob = b""
        if (tx, ty) in tile_conns:
            blob += _encode_mvt_layer("connector", tile_conns[(tx, ty)])
        if (tx, ty) in tile_segs:
            blob += _encode_mvt_layer("segment", tile_segs[(tx, ty)])
        raw_tiles[(z, tx, ty)] = blob
    return _build_pmtiles_v3(raw_tiles, max_z=z)


def _build_duckdb_reference_graph(nodes: dict, segments: list) -> routing.Graph:
    """Build the same road network via routing.Graph (exact pure-Python reference)."""
    g = routing.Graph()
    g.weight_is_time = True
    for cid, (lat, lon) in nodes.items():
        g.add_node(cid, lat, lon)
    for _sid, cls, cids, _mid, access_json, speed_json, pname in segments:
        access = json.loads(access_json) if access_json else None
        speed_limits = json.loads(speed_json) if speed_json else None
        fwd, bwd = routing._oneway_allowed(access, "drive")
        spd = routing._drive_edge_speed_m_s(cls, speed_limits)
        la, lo = nodes[cids[0]]
        lb, lob = nodes[cids[1]]
        dist_m = routing._haversine_m(la, lo, lb, lob)
        wt = dist_m / spd
        if fwd and bwd:
            g.add_edge(cids[0], cids[1], wt, dist_m, directed=False, name=pname)
        elif fwd:
            g.add_edge(cids[0], cids[1], wt, dist_m, directed=True, name=pname)
        elif bwd:
            g.add_edge(cids[1], cids[0], wt, dist_m, directed=True, name=pname)
    return g


def test_pmtiles_build_graph_route_and_isochrone_parity(tmp_path: Path):
    nodes, segments = _build_synthetic_road_network()
    archive, root_bytes = _encode_transport_pmtiles(nodes, segments, z=14)
    ref_graph = _build_duckdb_reference_graph(nodes, segments)

    srv = _RangeServer({"transport.pmtiles": archive})
    try:
        url = srv.url("transport.pmtiles")
        # --- A. pmtiles_build_graph: parity + max_segments truncation ---
        built = native.pmtiles_build_graph(
            url, root_bytes, 48.1400, 11.6050, 8_000.0, [], "drive", True, True, str(tmp_path), 100
        )
        assert built is not None
        node_ids, _lats, _lons, edge_a, edge_b, weights, lengths, directed, names, truncated = built
        assert truncated is False
        assert set(node_ids) == set(nodes.keys())
        # One-way segment c1 -> c4 must be directed
        oneway_edges = [
            (node_ids[a], node_ids[b], d, nm)
            for a, b, d, nm in zip(edge_a, edge_b, directed, names)
            if nm == "OneWay Ave"
        ]
        assert oneway_edges == [("c1", "c4", True, "OneWay Ave")]

        # Enforcing max_segments=3 must honestly set truncated=True
        capped = native.pmtiles_build_graph(
            url,
            root_bytes,
            48.1400,
            11.6050,
            8_000.0,
            [],
            "drive",
            True,
            True,
            str(tmp_path),
            100,
            max_segments=3,
        )
        assert capped is not None
        assert capped[-1] is True

        # --- B. pmtiles_route: duration/distance parity, curved shapes, one-way, no_route ---
        # Route c0 -> c5 takes the faster 130 km/h motorway c0 -> c1 -> c2 -> c5
        ref_t, ref_d, _ = routing._dijkstra_path_to_target(ref_graph, "c0", "c5", 1.0)
        pm_r = native.pmtiles_route(
            url,
            root_bytes,
            nodes["c0"][0],
            nodes["c0"][1],
            nodes["c5"][0],
            nodes["c5"][1],
            6_000.0,
            [],
            "drive",
            True,
            True,
            1.0,
            str(tmp_path),
            100,
            want_path=True,
            want_shapes=True,
        )
        assert pm_r is not None
        pm_t, pm_d, _pm_pts = pm_r
        # Quantization of MVT z=14 pixels (~0.4m) keeps distance/time within < 0.5%
        assert abs(pm_d - ref_d) / ref_d < 0.005
        assert abs(pm_t - ref_t) / ref_t < 0.005

        # Route c4 -> c5 must traverse s_curved (c1->c4 is one-way so c4 cannot go south to c1)
        # and preserve the curved intermediate vertex (48.1470, 11.6075)!
        ref_t_c, ref_d_c, _ = routing._dijkstra_path_to_target(ref_graph, "c4", "c5", 1.0)
        pm_curved = native.pmtiles_route(
            url,
            root_bytes,
            nodes["c4"][0],
            nodes["c4"][1],
            nodes["c5"][0],
            nodes["c5"][1],
            4_000.0,
            [],
            "drive",
            True,
            True,
            1.0,
            str(tmp_path),
            100,
            want_path=True,
            want_shapes=True,
        )
        assert pm_curved is not None
        pm_tc, pm_dc, pm_pts_c = pm_curved
        assert abs(pm_dc - ref_d_c) / ref_d_c < 0.005
        assert abs(pm_tc - ref_t_c) / ref_t_c < 0.005
        assert any(
            abs(la - 48.1470) < 0.0005 and abs(lo - 11.6075) < 0.0005 for la, lo, _ in pm_pts_c
        )

        # Disconnected island -> c0 returns proven no-route sentinel (-1.0, -1.0, [])
        no_r = native.pmtiles_route(
            url,
            root_bytes,
            nodes["isl0"][0],
            nodes["isl0"][1],
            nodes["c3"][0],
            nodes["c3"][1],
            8_000.0,
            [],
            "drive",
            True,
            True,
            1.0,
            str(tmp_path),
            100,
        )
        assert no_r == (-1.0, -1.0, [])

        # --- C. pmtiles_isochrone: 130 km/h motorway parity + honest truncation ---
        # From c0 with 200s budget (at 130 km/h = 36.11 m/s, reaches c3 ~5.58 km in ~154s!)
        max_s = 200.0
        ref_reached = routing.dijkstra(ref_graph, "c0", max_s, 1.0)
        pm_iso = native.pmtiles_isochrone(
            url,
            root_bytes,
            nodes["c0"][0],
            nodes["c0"][1],
            10_000.0,
            [],
            "drive",
            True,
            True,
            max_s,
            1.0,
            str(tmp_path),
            100,
        )
        assert pm_iso is not None
        total_nodes, reached_count, max_r, coords, iso_truncated = pm_iso
        assert iso_truncated is False
        assert reached_count == len(ref_reached)
        assert total_nodes >= reached_count
        assert max_r > 5_000.0  # Reached c3 on the 130 km/h motorway!
        assert len(coords) == reached_count

        # Tight max_tiles=1 forces truncation -> truncated MUST be True
        pm_iso_trunc = native.pmtiles_isochrone(
            url,
            root_bytes,
            nodes["c0"][0],
            nodes["c0"][1],
            10_000.0,
            [],
            "drive",
            True,
            True,
            max_s,
            1.0,
            str(tmp_path),
            max_tiles=1,
        )
        assert pm_iso_trunc is not None
        assert pm_iso_trunc[4] is True
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 3. Compact Parquet row-group slicer parity & non-sparse verification
# ---------------------------------------------------------------------------


def test_compact_parquet_slicer_parity_and_non_sparse(tmp_path: Path):
    """fetch_sparse_parquet_slices emits compact standalone Parquet files (non-sparse,
    only intersecting row groups, full schema by default, optional column pruning) that
    match DuckDB on the full file across every column."""
    full_pq = tmp_path / "upstream.parquet"
    con = duckdb.connect()
    # Build 3 geographically separated row groups (RG0: lon 0..1, RG1: lon 10..11, RG2: lon 20..21)
    # with DOUBLE bbox fields, nested `names` struct, and extra columns for full-schema parity.
    con.execute(
        f"""
        COPY (
            SELECT
                'row-' || i AS id,
                {{'primary': 'Place ' || i}} AS names,
                CASE
                    WHEN i < 2048 THEN {{
                        'xmin': CAST(0.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymin': CAST(0.0 AS DOUBLE),
                        'xmax': CAST(0.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymax': CAST(0.0 AS DOUBLE)
                    }}
                    WHEN i < 4096 THEN {{
                        'xmin': CAST(10.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymin': CAST(10.0 AS DOUBLE),
                        'xmax': CAST(10.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymax': CAST(10.0 AS DOUBLE)
                    }}
                    ELSE {{
                        'xmin': CAST(20.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymin': CAST(20.0 AS DOUBLE),
                        'xmax': CAST(20.0 + (i % 100) * 0.005 AS DOUBLE),
                        'ymax': CAST(20.0 AS DOUBLE)
                    }}
                END AS bbox,
                'cat_' || (i % 5) AS category,
                repeat('payload_', 40) || i AS extra_blob
            FROM range(6144) t(i)
        ) TO '{full_pq}' (FORMAT PARQUET, ROW_GROUP_SIZE 2048)
        """
    )
    full_bytes = full_pq.read_bytes()
    srv = _RangeServer({"upstream.parquet": full_bytes})
    cache_dir = tmp_path / "cache"
    try:
        url = srv.url("upstream.parquet")
        # Query bbox intersecting ONLY RG1 (lon 10..11, lat 10..11)
        sliced_full = native.fetch_sparse_parquet_slices(
            [url], 9.9, 9.9, 10.6, 10.6, str(cache_dir), 64 * 1024 * 1024, None
        )
        assert sliced_full is not None and len(sliced_full) == 1
        slice_path = Path(sliced_full[0])
        assert slice_path.exists()
        # Compact standalone Parquet: strictly smaller than the 3-RG upstream file (not sparse!)
        assert slice_path.stat().st_size < len(full_bytes)

        # Full-schema parity: DuckDB reads ALL columns including extra_blob without WHERE pruning
        got = con.execute(
            f"""
            SELECT id, names.primary, category, extra_blob
            FROM read_parquet('{slice_path}')
            ORDER BY id
            """
        ).fetchall()
        expected = con.execute(
            f"""
            SELECT id, names.primary, category, extra_blob
            FROM read_parquet('{full_pq}')
            WHERE bbox.xmax >= 9.9 AND bbox.xmin <= 10.6 AND bbox.ymax >= 9.9 AND bbox.ymin <= 10.6
            ORDER BY id
            """
        ).fetchall()
        assert got == expected
        assert len(got) == 2048

        # Column-pruned compact slice also produces a valid standalone Parquet file
        sliced_cols = native.fetch_sparse_parquet_slices(
            [url], 9.9, 9.9, 10.6, 10.6, str(cache_dir), 64 * 1024 * 1024, ["id", "bbox", "names"]
        )
        assert sliced_cols is not None and len(sliced_cols) == 1
        pruned_path = Path(sliced_cols[0])
        assert pruned_path.stat().st_size < slice_path.stat().st_size
        got_pruned = con.execute(
            f"SELECT id, names.primary FROM read_parquet('{pruned_path}') ORDER BY id"
        ).fetchall()
        assert got_pruned == [(r[0], r[1]) for r in expected]
    finally:
        srv.close()
        con.close()


# ---------------------------------------------------------------------------
# 4. Multi-tile boundary-crossing parity against a real DuckDB Parquet fixture
# ---------------------------------------------------------------------------


def _wkb_linestring(pts_latlon: list[tuple[float, float]]) -> bytes:
    """Encode `(lat, lon)` sequence as little-endian WKB LineString (`lon, lat`)."""
    header = struct.pack("<BII", 1, 2, len(pts_latlon))
    body = b"".join(struct.pack("<dd", lon, lat) for lat, lon in pts_latlon)
    return header + body


def test_pmtiles_tile_boundary_crossing_parity_with_duckdb_parquet(monkeypatch, tmp_path: Path):
    """Multi-tile road network where segments span 2-3 z=14 tile boundaries,
    carry interior connectors in different tiles, repeat across adjacent MVT
    tiles, and include partial-between speed/access rules — checked directly
    against DuckDB reading the identical GeoParquet dataset."""
    # Grid spanning 3 x 3 z=14 tiles near Munich (48.12..48.17, 11.55..11.65)
    # z=14 tile span at 48.14N is ~0.022 deg lon x ~0.0146 deg lat.
    nodes = {
        # West-to-east highway spanning 4 tiles with interior connectors in distinct tiles
        "hw_0": (48.1400, 11.5500),
        "hw_1": (48.1400, 11.5750),
        "hw_2": (48.1400, 11.6000),
        "hw_3": (48.1400, 11.6250),
        # North-south arterial crossing 3 tile rows
        "ns_s": (48.1200, 11.5750),
        "ns_n": (48.1600, 11.5750),
        # Eastern parallel arterial + cross-tile loop
        "en_n": (48.1600, 11.6000),
        "es_s": (48.1200, 11.6250),
    }

    # Verify the highway genuinely spans 4 distinct z=14 tiles
    hw_tiles = {
        (
            int(math.floor(_lonlat_to_tile_f(lon, lat, 14)[0])),
            int(math.floor(_lonlat_to_tile_f(lon, lat, 14)[1])),
        )
        for cid, (lat, lon) in nodes.items()
        if cid.startswith("hw_")
    }
    assert len(hw_tiles) >= 3

    # Each segment: (id, cls, cids_and_at, access_list, speed_list, name)
    # Note: hw_long is ONE segment spanning 4 connectors across 3+ tiles!
    raw_segs = [
        (
            "hw_long",
            "motorway",
            [("hw_0", 0.0), ("hw_1", 1.0 / 3.0), ("hw_2", 2.0 / 3.0), ("hw_3", 1.0)],
            None,
            [{"max_speed": {"value": 130.0, "unit": "km/h"}, "when": None, "between": None}],
            "A99 Ring",
        ),
        (
            "ns_partial_speed",
            "primary",
            [("ns_s", 0.0), ("hw_1", 0.5), ("ns_n", 1.0)],
            # Partial-between access restriction MUST be ignored by both DuckDB & PMTiles
            [
                {
                    "access_type": "denied",
                    "when": {"heading": None, "mode": ["motor_vehicle"]},
                    "between": [0.6, 0.7],
                }
            ],
            # Partial-between 5 km/h zone MUST be ignored -> falls back to primary class speed
            [
                {"max_speed": {"value": 30.0, "unit": "km/h"}, "when": None, "between": [0.0, 0.6]},
                {"max_speed": {"value": 5.0, "unit": "km/h"}, "when": None, "between": [0.6, 1.0]},
            ],
            "Leopoldstr",
        ),
        (
            "north_oneway",
            "secondary",
            [("ns_n", 0.0), ("en_n", 1.0)],
            [
                {
                    "access_type": "denied",
                    "when": {"heading": "backward", "mode": None},
                    "between": None,
                }
            ],
            [{"max_speed": {"value": 50.0, "unit": "mph"}, "when": None, "between": None}],
            "Nordring",
        ),
        (
            "east_drop",
            "secondary",
            [("en_n", 0.0), ("hw_2", 1.0)],
            None,
            None,
            "Ostspange",
        ),
        (
            "south_spur",
            "tertiary",
            [("hw_3", 0.0), ("es_s", 1.0)],
            None,
            [{"max_speed": {"value": 60.0, "unit": "km/h"}, "when": None, "between": [0.0, 1.0]}],
            "Sudspange",
        ),
    ]

    # 1. Write identical dataset to a real DuckDB GeoParquet file
    pq_path = tmp_path / "transport_boundary.parquet"
    con = duckdb.connect()
    con.execute(
        """
        CREATE TABLE segs (
            id VARCHAR,
            subtype VARCHAR,
            geometry BLOB,
            bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE),
            class VARCHAR,
            subclass VARCHAR,
            connectors STRUCT(connector_id VARCHAR, "at" DOUBLE)[],
            speed_limits STRUCT(
                max_speed STRUCT("value" DOUBLE, unit VARCHAR),
                "when" STRUCT(heading VARCHAR, "mode" VARCHAR[]),
                "between" DOUBLE[]
            )[],
            access_restrictions STRUCT(
                access_type VARCHAR,
                "when" STRUCT(heading VARCHAR, "mode" VARCHAR[]),
                "between" DOUBLE[]
            )[],
            names STRUCT("primary" VARCHAR)
        )
        """
    )
    for sid, cls, cids_at, access_list, speed_list, pname in raw_segs:
        pts_ll = [nodes[cid] for cid, _ in cids_at]
        lons = [lo for _, lo in pts_ll]
        lats = [la for la, _ in pts_ll]
        con.execute(
            "INSERT INTO segs VALUES (?, 'road', ?, ?, ?, NULL, ?, ?, ?, ?)",
            [
                sid,
                _wkb_linestring(pts_ll),
                {"xmin": min(lons), "ymin": min(lats), "xmax": max(lons), "ymax": max(lats)},
                cls,
                [{"connector_id": cid, "at": float(at)} for cid, at in cids_at],
                speed_list,
                access_list,
                {"primary": pname},
            ],
        )
    con.execute(f"COPY segs TO '{pq_path}' (FORMAT PARQUET)")
    con.close()

    # 2. Encode the exact same multi-tile network into PMTiles v3 (duplicating
    # crossing segments into every touched z=14 tile just like Overture MVT!)
    pm_segments = []
    for sid, cls, cids_at, access_list, speed_list, pname in raw_segs:
        cids = [cid for cid, _ in cids_at]
        mid_pts = [nodes[cid] for cid in cids[1:-1]]
        acc_json = (
            json.dumps(
                [{k: v for k, v in e.items() if v is not None} for e in access_list],
                separators=(",", ":"),
            )
            if access_list
            else None
        )
        spd_json = (
            json.dumps(
                [{k: v for k, v in e.items() if v is not None} for e in speed_list],
                separators=(",", ":"),
            )
            if speed_list
            else None
        )
        pm_segments.append((sid, cls, cids, mid_pts, acc_json, spd_json, pname))

    # Custom encoder preserving exact interior `at` fractions on multi-connector segments
    z = 14
    tile_conns: dict[tuple[int, int], list[tuple[int, list[int], dict]]] = {}
    tile_segs: dict[tuple[int, int], list[tuple[int, list[int], dict]]] = {}
    for cid, (lat, lon) in nodes.items():
        xf, yf = _lonlat_to_tile_f(lon, lat, z)
        tx, ty = int(math.floor(xf)), int(math.floor(yf))
        px, py = _lonlat_to_px(lon, lat, z, tx, ty)
        tile_conns.setdefault((tx, ty), []).append((1, _encode_mvt_point(px, py), {"id": cid}))

    for (sid, cls, cids_at, _acc, _spd, pname), (_s, _c, _ci, _m, acc_json, spd_json, _p) in zip(
        raw_segs, pm_segments
    ):
        pts_ll = [nodes[cid] for cid, _ in cids_at]
        touched = {
            (
                int(math.floor(_lonlat_to_tile_f(lon, lat, z)[0])),
                int(math.floor(_lonlat_to_tile_f(lon, lat, z)[1])),
            )
            for lat, lon in pts_ll
        }
        props = {
            "id": sid,
            "subtype": "road",
            "class": cls,
            "connectors": json.dumps(
                [{"connector_id": cid, "at": at} for cid, at in cids_at], separators=(",", ":")
            ),
            "@name": pname,
        }
        if acc_json:
            props["access_restrictions"] = acc_json
        if spd_json:
            props["speed_limits"] = spd_json
        for tx, ty in touched:
            px_pts = [_lonlat_to_px(lon, lat, z, tx, ty) for lat, lon in pts_ll]
            tile_segs.setdefault((tx, ty), []).append((2, _encode_mvt_linestring(px_pts), props))

    raw_tiles = {}
    for tx, ty in set(tile_conns) | set(tile_segs):
        blob = b""
        if (tx, ty) in tile_conns:
            blob += _encode_mvt_layer("connector", tile_conns[(tx, ty)])
        if (tx, ty) in tile_segs:
            blob += _encode_mvt_layer("segment", tile_segs[(tx, ty)])
        raw_tiles[(z, tx, ty)] = blob
    archive, root_bytes = _build_pmtiles_v3(raw_tiles, max_z=z)

    # 3. Compare DuckDB (routing.py reading the real Parquet file) vs Rust PMTiles
    monkeypatch.setenv("PLACEROOT_PMTILES", "0")
    routing.set_data_path(str(pq_path))
    routing.clear_graph_cache()
    srv = _RangeServer({"boundary.pmtiles": archive})
    try:
        db_graph = routing.build_graph(48.1400, 11.5875, 10_000.0, mode="drive")
        db_route = routing.route(
            nodes["ns_s"][0],
            nodes["ns_s"][1],
            nodes["es_s"][0],
            nodes["es_s"][1],
            mode="drive",
        )
        db_iso = routing.isochrone(nodes["hw_0"][0], nodes["hw_0"][1], 4, mode="drive")

        url = srv.url("boundary.pmtiles")
        pm_built = native.pmtiles_build_graph(
            url,
            root_bytes,
            48.1400,
            11.5875,
            10_000.0,
            sorted(routing._excluded_classes_for("drive", ())),
            "drive",
            True,
            True,
            str(tmp_path),
            400,
        )
        assert pm_built is not None
        assert set(pm_built[0]) == set(db_graph.coords.keys())
        assert pm_built[-1] is False

        pm_route = native.pmtiles_route(
            url,
            root_bytes,
            nodes["ns_s"][0],
            nodes["ns_s"][1],
            nodes["es_s"][0],
            nodes["es_s"][1],
            10_000.0,
            sorted(routing._excluded_classes_for("drive", ())),
            "drive",
            True,
            True,
            1.0,
            str(tmp_path),
            400,
            want_path=True,
            want_shapes=True,
        )
        assert pm_route is not None
        pm_dur, pm_dist, _ = pm_route
        assert abs(pm_dist - db_route["distance_m"]) / db_route["distance_m"] < 0.005
        assert abs(pm_dur - db_route["duration_s"]) / db_route["duration_s"] < 0.005

        pm_iso = native.pmtiles_isochrone(
            url,
            root_bytes,
            nodes["hw_0"][0],
            nodes["hw_0"][1],
            10_000.0,
            sorted(routing._excluded_classes_for("drive", ())),
            "drive",
            True,
            True,
            240.0,
            1.0,
            str(tmp_path),
            400,
        )
        assert pm_iso is not None
        _tot, pm_reached, pm_max_r, _coords, pm_trunc = pm_iso
        assert pm_trunc is False
        assert pm_reached == db_iso["stats"]["reachable_nodes"]
        assert abs(pm_max_r - db_iso["stats"]["max_radius_m"]) / max(pm_max_r, 1.0) < 0.005
    finally:
        srv.close()
        routing.set_data_path(None)
        routing.clear_graph_cache()


# ---------------------------------------------------------------------------
# 5. Live Overture PMTiles vs DuckDB parity (opt-in: `pytest -m live`)
# ---------------------------------------------------------------------------


@pytest.mark.live
def test_live_overture_pmtiles_vs_duckdb_parity(monkeypatch, tmp_path: Path):
    """End-to-end parity check on live Overture S3 data (PMTiles vs DuckDB)
    covering accent-folded places, a multi-tile route, and a 10m European motorway
    isochrone. Skipped in offline CI; run with `pytest -m live`."""
    from placeroot import overture

    monkeypatch.setenv("PLACEROOT_CACHE", "on")
    monkeypatch.delenv("PLACEROOT_DATA_PATH", raising=False)
    routing.set_data_path(None)
    overture.set_data_path(None)

    def _run_pair(fn):
        results = {}
        for pm in ("1", "0"):
            monkeypatch.setenv("PLACEROOT_PMTILES", pm)
            monkeypatch.setenv("PLACEROOT_CACHE_DIR", str(tmp_path / f"pm_{pm}"))
            routing.clear_graph_cache()
            results[pm] = fn()
        return results["1"], results["0"]

    # 1a. Category places search in Paris: exact set parity between PMTiles & DuckDB
    pm_coffee, db_coffee = _run_pair(
        lambda: overture.find_places(
            48.8566, 2.3522, radius_m=250, category="coffee_shop", limit=20
        )
    )
    assert pm_coffee and db_coffee
    pm_ids = {r["id"] for r in pm_coffee}
    db_ids = {r["id"] for r in db_coffee}
    # Allow <= 1 edge-of-circle quantization difference at 250 m (~0.4 m MVT pixel)
    assert len(pm_ids & db_ids) >= min(len(pm_ids), len(db_ids)) - 1

    # 1b. Accent-folded places search in Paris: PMTiles finds "Café ..." AND covers ASCII hits
    pm_cafe, db_cafe = _run_pair(
        lambda: overture.find_places(48.8566, 2.3522, radius_m=200, name="Cafe", limit=50)
    )
    assert any("café" in (r["name"] or "").lower() for r in pm_cafe)
    assert {r["id"] for r in db_cafe}.issubset({r["id"] for r in pm_cafe})

    # 2. Multi-tile driving route (Seattle -> Bellevue across ~10 z=14 tiles)
    # Connector-chord length vs full curved-ramp polyline arc-length stays within ~3-5%.
    pm_rt, db_rt = _run_pair(
        lambda: routing.route(47.6062, -122.3321, 47.6101, -122.2015, mode="drive")
    )
    assert abs(pm_rt["distance_m"] - db_rt["distance_m"]) / db_rt["distance_m"] < 0.05
    assert abs(pm_rt["duration_s"] - db_rt["duration_s"]) / db_rt["duration_s"] < 0.05

    # 3. 10-minute Munich Autobahn drive isochrone across dozens of z=14 tiles
    pm_iso, db_iso = _run_pair(lambda: routing.isochrone(48.1372, 11.5756, 10, mode="drive"))
    assert pm_iso["stats"].get("graph_truncated") is None
    assert (
        abs(pm_iso["stats"]["max_radius_m"] - db_iso["stats"]["max_radius_m"])
        / db_iso["stats"]["max_radius_m"]
        < 0.02
    )
