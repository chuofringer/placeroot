"""reverse_geocode() and its nearest-address and nearest-division lookups."""

import sys as _sys

import duckdb

_pkg = _sys.modules["placeroot.geocode"]


def _nearest_address(lat: float, lon: float) -> dict | None:
    """Nearest address point within an expanding search radius, or None if none found nearby
    or the addresses theme is unreachable/missing (degrade, don't raise).

    Reads through addresses._from_source, so this hop shares the tile cache
    (and the tiles themselves) with address_at rather than re-scanning S3 on
    every call — issue #189. Cache resolution can itself raise
    UpstreamUnavailable, which is caught alongside the query's own DB errors:
    this function's contract is to degrade to a divisions-only answer on any
    addresses-side failure, and "the cache could not reach upstream to
    materialize a tile" is one of those.
    """
    from placeroot import pmtiles as _pmtiles

    if _pmtiles.enabled():
        pm_used = False
        for radius_m in (200.0, 1000.0):
            feats = _pmtiles.query("addresses", ["address"], lat, lon, radius_m, type_="address")
            if feats is None:
                break
            pm_used = True
            if feats:
                feats.sort(key=lambda f: f[3])
                _layer, flat, flon, dist_m, _area, props = feats[0]
                return {
                    "street": props.get("street"),
                    "number": props.get("number"),
                    "postcode": props.get("postcode"),
                    "lat": round(flat, 6),
                    "lon": round(flon, 6),
                    "distance_m": round(dist_m, 1),
                }
        if pm_used:
            # No address within 1 km in PMTiles (sparse/unmapped area like Greece) —
            # degrade cleanly instead of running a slow 5 km S3 Parquet scan.
            return None

    glob = _pkg.addresses._upstream_glob()
    cols = _pkg.overture.probe_schema(glob)
    if cols is not None and "street" not in cols:
        return None
    for radius_m in (200, 1000, 5000):
        bbox_filter, distance_filter, params, bbox, _radius_m = _pkg.overture.area_geometry(
            lat, lon, radius_m
        )
        try:
            sql = f"""
                SELECT street, number, postcode, bbox.ymin AS lat, bbox.xmin AS lon,
                       round({_pkg.overture.DISTANCE_EXPR}, 1) AS distance_m
                FROM {_pkg.addresses._from_source(bbox)}
                WHERE {bbox_filter} AND {distance_filter}
                ORDER BY distance_m
                LIMIT 1
            """
            with _pkg.overture.read_conn() as rc:
                row = rc.execute(sql, params).fetchone()
        except (duckdb.Error, _pkg.overture.UpstreamUnavailable) as e:
            _pkg.logger.warning("addresses theme query failed, degrading to divisions-only: %s", e)
            return None
        if row:
            return {
                "street": row[0],
                "number": row[1],
                "postcode": row[2],
                "lat": round(row[3], 6),
                "lon": round(row[4], 6),
                "distance_m": row[5],
            }
    return None


def _nearest_division(lat: float, lon: float, country: str | None = None) -> dict | None:
    """Nearest locality-ish division to a point, scanning the divisions theme.

    `country` (#223) restricts the search to one country, for callers that
    already know which one the point is in and would contradict themselves by
    naming a place across the border. Left None by reverse_geocode, which
    knows only the coordinate and so wants the nearest division full stop.

    Also returns the row's own "country" (ISO 3166-1 alpha-2) and "region"
    (ISO 3166-2), when the active dataset carries those columns, so
    reverse_geocode can surface them without a second query (#446) — the
    same columns this query already reads for the `country` filter above.
    """
    from placeroot import pmtiles as _pmtiles

    if _pmtiles.enabled():
        for radius_m in (2000.0, 20000.0):
            feats = _pmtiles.query("divisions", ["division"], lat, lon, radius_m, type_="division")
            if feats is None:
                break
            candidates = []
            for _layer, _flat, _flon, dist_m, _area, props in feats:
                sub = props.get("subtype")
                if sub not in ("locality", "localadmin", "neighborhood"):
                    continue
                if country and props.get("country") != country:
                    continue
                pname = _pmtiles.primary_name(props)
                if not pname:
                    continue
                candidates.append((dist_m, pname, sub, props))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                _d, pname, sub, props = candidates[0]
                hier = _pmtiles.parse_json_prop(props.get("hierarchies"))
                chain = _pkg._admin_context(hier, self_name=pname)
                result = {"name": pname, "subtype": sub, "admin_context": [*chain, pname]}
                if props.get("country") is not None:
                    result["country"] = props["country"]
                if props.get("region") is not None:
                    result["region"] = props["region"]
                return result

    glob = _pkg.overture.upstream_glob(theme="divisions", type_="division")
    cols = _pkg.overture.probe_schema(glob)
    if cols is not None and "names" not in cols:
        return None
    has_country = cols is None or "country" in cols
    has_region = cols is None or "region" in cols
    country_filter = ""
    if country and has_country:
        country_filter = "AND country = $country"
    country_expr = "country" if has_country else "NULL"
    region_expr = "region" if has_region else "NULL"
    for radius_m in (2000, 20000, 100000):
        bbox_filter, distance_filter, params, _bbox, _radius_m = _pkg.overture.area_geometry(
            lat, lon, radius_m
        )
        if country_filter:
            params = {**params, "country": country}
        sql = f"""
            SELECT names.primary AS name, subtype, hierarchies,
                   {country_expr} AS country, {region_expr} AS region,
                   round({_pkg.overture.DISTANCE_EXPR}, 1) AS distance_m
            FROM read_parquet('{glob}', hive_partitioning=1)
            WHERE {bbox_filter} AND {distance_filter}
              AND subtype IN ('locality', 'localadmin', 'neighborhood')
              {country_filter}
            ORDER BY distance_m
            LIMIT 1
        """
        try:
            with _pkg.overture.read_conn() as rc:
                row = rc.execute(sql, params).fetchone()
        except duckdb.Error as e:
            _pkg.logger.warning("divisions theme query failed: %s", e)
            return None
        if row:
            chain = _pkg._admin_context(row[2], self_name=row[0])
            result = {"name": row[0], "subtype": row[1], "admin_context": [*chain, row[0]]}
            if row[3] is not None:
                result["country"] = row[3]
            if row[4] is not None:
                result["region"] = row[4]
            return result
    return None


def reverse_geocode(lat: float, lon: float) -> dict:
    """Nearest address (street/number/postcode) plus its containing division chain.

    Degrades to a divisions-only result — noting it via "source" and
    "note" — if the addresses theme is unreachable or missing, rather than
    failing the call: addresses is Overture's newest, least complete theme,
    so this is the expected degraded path, not a rare edge case.

    Also carries top-level "country" (ISO 3166-1 alpha-2) and "region"
    (ISO 3166-2), off the same nearest-division row admin_context is built
    from, when the active dataset has those columns — omitted, not
    null-filled, otherwise (#446).
    """
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_addr = pool.submit(_nearest_address, lat, lon)
        f_div = pool.submit(_pkg._nearest_division, lat, lon)
        address = f_addr.result()
        division = f_div.result()
    admin_context = division["admin_context"] if division else []

    if address is not None:
        result = {
            "address": {
                "street": address["street"],
                "number": address["number"],
                "postcode": address["postcode"],
            },
            "lat": address["lat"],
            "lon": address["lon"],
            "distance_m": address["distance_m"],
            "admin_context": admin_context,
            "source": "address",
        }
    else:
        result = {
            "address": None,
            "lat": lat,
            "lon": lon,
            "distance_m": None,
            "admin_context": admin_context,
            "source": "divisions_only",
            "note": (
                "no nearby address found (addresses theme unavailable, missing, or sparse here)"
            ),
        }
    if division:
        if "country" in division:
            result["country"] = division["country"]
        if "region" in division:
            result["region"] = division["region"]
    return result
