#!/usr/bin/env python3
"""Fetch and bundle Overture official PMTiles v3 headers + root directories.

Each bundled `.pmroot` file stores bytes `0 .. root_off + root_len` (3-16 KB
per theme, ~55 KB total for all 6 themes), saving 1 cold S3 RTT per theme on
every fresh process.
"""

from __future__ import annotations

import struct
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_ROOT = ROOT / "src" / "placeroot" / "data" / "pmtiles-roots"
THEMES = ("places", "buildings", "base", "divisions", "addresses", "transportation")


def main() -> int:
    release = sys.argv[1] if len(sys.argv) > 1 else None
    if release is None:
        sys.path.insert(0, str(ROOT / "src"))
        from placeroot import release as release_mod

        release = release_mod.PINNED_RELEASE

    out_dir = OUT_ROOT / release
    out_dir.mkdir(parents=True, exist_ok=True)
    base_url = f"https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/{release}"
    total = 0
    for theme in THEMES:
        url = f"{base_url}/{theme}.pmtiles"
        req = urllib.request.Request(url, headers={"Range": "bytes=0-16383"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            head = resp.read()
        assert head[:7] == b"PMTiles", f"Unexpected magic for {theme}"
        root_off, root_len = struct.unpack_from("<QQ", head, 8)
        end = root_off + root_len
        if end > len(head):
            req2 = urllib.request.Request(url, headers={"Range": f"bytes=0-{end - 1}"})
            with urllib.request.urlopen(req2, timeout=20) as resp2:
                head = resp2.read()
        data = head[:end]
        out = out_dir / f"{theme}.pmroot"
        out.write_bytes(data)
        total += len(data)
        print(f"  {out.name:24s} {len(data):6d} bytes (max_z={head[101]})")
    print(f"Total bundled PMTiles roots for {release}: {total / 1024:.1f} KiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
