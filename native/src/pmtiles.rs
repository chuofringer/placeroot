//! Fast HTTP/2 Overture PMTiles v3 + MVT spatial query engine.
//!
//! Uses bundled 3-16 KiB PMTiles root directories to resolve any point or
//! radius query in 2 RTTs over HTTP/2 (leaf dir + tile) with local disk
//! caching of leaf directories and MVT tiles.

use crate::s3_fast::{client, get_range_hedged, runtime, sha256_hex16};
use flate2::read::GzDecoder;
use std::collections::{HashMap, HashSet};
use std::f64::consts::PI;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tokio::sync::Semaphore;

const EARTH_RADIUS_M: f64 = 6_371_000.0;
const MAX_TILES_PER_QUERY: usize = 25;
const MAX_CONCURRENT_TILE_FETCHES: usize = 64;

static PM_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug)]
pub enum PropVal {
    Str(String),
    Float(f64),
    Int(i64),
    Bool(bool),
}

pub struct DecodedFeature {
    pub layer: String,
    pub lat: f64,
    pub lon: f64,
    pub distance_m: f64,
    pub area_m2: f64,
    pub props: Vec<(String, PropVal)>,
}

fn haversine_m(lat1: f64, lon1: f64, lat2: f64, lon2: f64) -> f64 {
    let p1 = lat1.to_radians();
    let p2 = lat2.to_radians();
    let dp = (lat2 - lat1).to_radians();
    let dl = (lon2 - lon1).to_radians();
    let a = (dp / 2.0).sin().powi(2) + p1.cos() * p2.cos() * (dl / 2.0).sin().powi(2);
    2.0 * EARTH_RADIUS_M * a.sqrt().min(1.0).asin()
}

fn lonlat_to_tile_f(lon: f64, lat: f64, z: u8) -> (f64, f64) {
    let n = (1u64 << z) as f64;
    let xf = (lon + 180.0) / 360.0 * n;
    let lat_rad = lat.clamp(-85.05112878, 85.05112878).to_radians();
    let yf = (1.0 - lat_rad.tan().asinh() / PI) / 2.0 * n;
    (xf, yf)
}

fn tile_pixel_to_lonlat(z: u8, tx: u64, ty: u64, px: f64, py: f64, extent: f64) -> (f64, f64) {
    let n = (1u64 << z) as f64;
    let lon = (tx as f64 + px / extent) / n * 360.0 - 180.0;
    let y_norm = (ty as f64 + py / extent) / n;
    let lat = (PI * (1.0 - 2.0 * y_norm)).sinh().atan().to_degrees();
    (lon, lat)
}

fn zxy_to_tile_id(z: u8, x: u64, y: u64) -> u64 {
    let acc = ((1u64 << (2 * z)) - 1) / 3;
    let n = 1u64 << z;
    let mut s = n >> 1;
    let (mut tx, mut ty) = (x, y);
    let mut d = 0u64;
    while s > 0 {
        let rx = u64::from((tx & s) > 0);
        let ry = u64::from((ty & s) > 0);
        d += s * s * ((3 * rx) ^ ry);
        if ry == 0 {
            if rx == 1 {
                tx = n - 1 - tx;
                ty = n - 1 - ty;
            }
            std::mem::swap(&mut tx, &mut ty);
        }
        s >>= 1;
    }
    acc + d
}

fn read_varint(buf: &[u8], pos: &mut usize) -> Option<u64> {
    let (mut val, mut shift) = (0u64, 0u32);
    while *pos < buf.len() {
        let b = buf[*pos];
        *pos += 1;
        val |= ((b & 0x7f) as u64) << shift;
        if b & 0x80 == 0 {
            return Some(val);
        }
        shift += 7;
        if shift >= 64 {
            return None;
        }
    }
    None
}

#[inline]
fn zigzag(v: u64) -> i64 {
    ((v >> 1) as i64) ^ (-((v & 1) as i64))
}

fn gunzip(data: &[u8]) -> Result<Vec<u8>, String> {
    let mut dec = GzDecoder::new(data);
    let mut out = Vec::new();
    dec.read_to_end(&mut out)
        .map_err(|e| format!("gunzip failed: {e}"))?;
    Ok(out)
}

fn decode_dir(data: &[u8]) -> Result<Vec<(u64, u64, u64, u64)>, String> {
    let mut pos = 0;
    let n = read_varint(data, &mut pos).ok_or("bad dir len")? as usize;
    let mut tids = Vec::with_capacity(n);
    let mut last = 0u64;
    for _ in 0..n {
        last += read_varint(data, &mut pos).ok_or("bad tid")?;
        tids.push(last);
    }
    let mut rls = Vec::with_capacity(n);
    for _ in 0..n {
        rls.push(read_varint(data, &mut pos).ok_or("bad rl")?);
    }
    let mut lens = Vec::with_capacity(n);
    for _ in 0..n {
        lens.push(read_varint(data, &mut pos).ok_or("bad len")?);
    }
    let mut offs = Vec::with_capacity(n);
    for i in 0..n {
        let o = read_varint(data, &mut pos).ok_or("bad off")?;
        if o == 0 && i > 0 {
            offs.push(offs[i - 1] + lens[i - 1]);
        } else {
            offs.push(o.saturating_sub(1));
        }
    }
    Ok((0..n).map(|i| (tids[i], offs[i], lens[i], rls[i])).collect())
}

fn find_in_dir(entries: &[(u64, u64, u64, u64)], tid: u64) -> Option<(bool, u64, u64)> {
    let (mut lo, mut hi) = (0isize, entries.len() as isize - 1);
    while lo <= hi {
        let mid = ((lo + hi) / 2) as usize;
        let (etid, off, len, rl) = entries[mid];
        if tid < etid {
            hi = mid as isize - 1;
        } else if rl == 0 {
            if mid + 1 < entries.len() && tid >= entries[mid + 1].0 {
                lo = mid as isize + 1;
            } else {
                return Some((true, off, len));
            }
        } else if tid < etid + rl {
            return Some((false, off, len));
        } else {
            lo = mid as isize + 1;
        }
    }
    None
}

async fn fetch_cached_range(
    url: &str,
    start: u64,
    len: u64,
    cache_path: &Path,
) -> Result<Vec<u8>, String> {
    if let Ok(raw) = fs::read(cache_path) {
        return Ok(raw);
    }
    let hdr = format!("bytes={start}-{}", start + len - 1);
    let (bytes, _) = get_range_hedged(client(), url, &hdr).await?;
    if let Some(parent) = cache_path.parent() {
        let _ = fs::create_dir_all(parent);
        let seq = PM_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = parent.join(format!(
            "{}.{}.{seq}.tmp",
            cache_path.file_name().unwrap().to_string_lossy(),
            std::process::id()
        ));
        if fs::write(&tmp, &bytes).is_ok() {
            let _ = fs::rename(&tmp, cache_path);
        }
    }
    Ok(bytes)
}

fn point_in_rings(qx: f64, qy: f64, rings: &[Vec<(f64, f64)>]) -> bool {
    let mut inside = false;
    for ring in rings {
        let n = ring.len();
        if n < 3 {
            continue;
        }
        let mut j = n - 1;
        for i in 0..n {
            let (xi, yi) = ring[i];
            let (xj, yj) = ring[j];
            if ((yi > qy) != (yj > qy)) && (qx < (xj - xi) * (qy - yi) / (yj - yi) + xi) {
                inside = !inside;
            }
            j = i;
        }
    }
    inside
}

/// Decode MVT geometry commands into lists of pixel coordinate rings/lines/points.
fn decode_mvt_geom(cmds: &[u32]) -> Vec<Vec<(f64, f64)>> {
    let mut paths: Vec<Vec<(f64, f64)>> = Vec::new();
    let mut cur: Vec<(f64, f64)> = Vec::new();
    let (mut x, mut y) = (0i64, 0i64);
    let mut i = 0;
    while i < cmds.len() {
        let word = cmds[i];
        i += 1;
        let cmd_id = word & 0x7;
        let count = (word >> 3) as usize;
        match cmd_id {
            1 => {
                // MoveTo
                for _ in 0..count {
                    if i + 1 >= cmds.len() {
                        break;
                    }
                    x += zigzag(cmds[i] as u64);
                    y += zigzag(cmds[i + 1] as u64);
                    i += 2;
                    if !cur.is_empty() {
                        paths.push(std::mem::take(&mut cur));
                    }
                    cur.push((x as f64, y as f64));
                }
            }
            2 => {
                // LineTo
                for _ in 0..count {
                    if i + 1 >= cmds.len() {
                        break;
                    }
                    x += zigzag(cmds[i] as u64);
                    y += zigzag(cmds[i + 1] as u64);
                    i += 2;
                    cur.push((x as f64, y as f64));
                }
            }
            7 => {
                // ClosePath
                if let Some(&first) = cur.first() {
                    if cur.last() != Some(&first) {
                        cur.push(first);
                    }
                }
                if !cur.is_empty() {
                    paths.push(std::mem::take(&mut cur));
                }
            }
            _ => break,
        }
    }
    if !cur.is_empty() {
        paths.push(cur);
    }
    paths
}

fn parse_mvt_value(buf: &[u8]) -> Option<PropVal> {
    let mut pos = 0;
    while pos < buf.len() {
        let tag = read_varint(buf, &mut pos)?;
        let field = tag >> 3;
        let wt = tag & 7;
        match (field, wt) {
            (1, 2) => {
                let len = read_varint(buf, &mut pos)? as usize;
                let s = String::from_utf8_lossy(buf.get(pos..pos + len)?).into_owned();
                return Some(PropVal::Str(s));
            }
            (2, 5) => {
                let b: [u8; 4] = buf.get(pos..pos + 4)?.try_into().ok()?;
                return Some(PropVal::Float(f32::from_le_bytes(b) as f64));
            }
            (3, 1) => {
                let b: [u8; 8] = buf.get(pos..pos + 8)?.try_into().ok()?;
                return Some(PropVal::Float(f64::from_le_bytes(b)));
            }
            (4, 0) | (5, 0) => {
                let v = read_varint(buf, &mut pos)?;
                return Some(PropVal::Int(v as i64));
            }
            (6, 0) => {
                let v = read_varint(buf, &mut pos)?;
                return Some(PropVal::Int(zigzag(v)));
            }
            (7, 0) => {
                let v = read_varint(buf, &mut pos)?;
                return Some(PropVal::Bool(v != 0));
            }
            (_, 0) => {
                read_varint(buf, &mut pos)?;
            }
            (_, 1) => pos += 8,
            (_, 2) => {
                let len = read_varint(buf, &mut pos)? as usize;
                pos += len;
            }
            (_, 5) => pos += 4,
            _ => return None,
        }
    }
    None
}

fn skip_pb_field(buf: &[u8], pos: &mut usize, wt: u64) -> Option<()> {
    match wt {
        0 => {
            read_varint(buf, pos)?;
        }
        1 => *pos += 8,
        2 => {
            let len = read_varint(buf, pos)? as usize;
            *pos += len;
        }
        5 => *pos += 4,
        _ => return None,
    }
    Some(())
}

#[allow(clippy::too_many_arguments)]
fn decode_mvt_tile(
    mvt: &[u8],
    z: u8,
    tx: u64,
    ty: u64,
    want_layers: &[String],
    q_lat: f64,
    q_lon: f64,
    radius_m: f64,
    point_in_poly_only: bool,
    out: &mut Vec<DecodedFeature>,
) {
    let (qxf, qyf) = lonlat_to_tile_f(q_lon, q_lat, z);
    let mut pos = 0;
    while pos < mvt.len() {
        let Some(tag) = read_varint(mvt, &mut pos) else {
            break;
        };
        let field = tag >> 3;
        let wt = tag & 7;
        if field == 3 && wt == 2 {
            let Some(len) = read_varint(mvt, &mut pos) else {
                break;
            };
            let end = (pos + len as usize).min(mvt.len());
            let layer_buf = &mvt[pos..end];
            pos = end;

            let mut name = String::new();
            let mut extent: f64 = 4096.0;
            let mut keys: Vec<String> = Vec::new();
            let mut vals: Vec<Option<PropVal>> = Vec::new();
            let mut raw_features: Vec<&[u8]> = Vec::new();

            let mut lp = 0;
            while lp < layer_buf.len() {
                let Some(lt) = read_varint(layer_buf, &mut lp) else {
                    break;
                };
                let lf = lt >> 3;
                let lwt = lt & 7;
                match (lf, lwt) {
                    (1, 2) => {
                        let Some(n) = read_varint(layer_buf, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_buf.len());
                        name = String::from_utf8_lossy(&layer_buf[lp..e]).into_owned();
                        lp = e;
                    }
                    (2, 2) => {
                        let Some(n) = read_varint(layer_buf, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_buf.len());
                        raw_features.push(&layer_buf[lp..e]);
                        lp = e;
                    }
                    (3, 2) => {
                        let Some(n) = read_varint(layer_buf, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_buf.len());
                        keys.push(String::from_utf8_lossy(&layer_buf[lp..e]).into_owned());
                        lp = e;
                    }
                    (4, 2) => {
                        let Some(n) = read_varint(layer_buf, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_buf.len());
                        vals.push(parse_mvt_value(&layer_buf[lp..e]));
                        lp = e;
                    }
                    (5, 0) => {
                        if let Some(ex) = read_varint(layer_buf, &mut lp) {
                            extent = ex as f64;
                        }
                    }
                    _ => {
                        if skip_pb_field(layer_buf, &mut lp, lwt).is_none() {
                            break;
                        }
                    }
                }
            }

            if !want_layers.iter().any(|w| w == &name) {
                continue;
            }

            let qpx = (qxf - tx as f64) * extent;
            let qpy = (qyf - ty as f64) * extent;
            let m_per_px = (40_075_016.686 * q_lat.to_radians().cos())
                / ((1u64 << z) as f64 * extent);

            for feat in raw_features {
                let mut fp = 0;
                let mut gtype = 0u64;
                let mut tags: Vec<usize> = Vec::new();
                let mut geom_cmds: Vec<u32> = Vec::new();

                while fp < feat.len() {
                    let Some(ft) = read_varint(feat, &mut fp) else {
                        break;
                    };
                    let ff = ft >> 3;
                    let fwt = ft & 7;
                    match (ff, fwt) {
                        (2, 2) => {
                            let Some(n) = read_varint(feat, &mut fp) else {
                                break;
                            };
                            let e = (fp + n as usize).min(feat.len());
                            let mut tp = fp;
                            while tp < e {
                                if let Some(v) = read_varint(feat, &mut tp) {
                                    tags.push(v as usize);
                                } else {
                                    break;
                                }
                            }
                            fp = e;
                        }
                        (3, 0) => {
                            if let Some(v) = read_varint(feat, &mut fp) {
                                gtype = v;
                            }
                        }
                        (4, 2) => {
                            let Some(n) = read_varint(feat, &mut fp) else {
                                break;
                            };
                            let e = (fp + n as usize).min(feat.len());
                            let mut gp = fp;
                            while gp < e {
                                if let Some(v) = read_varint(feat, &mut gp) {
                                    geom_cmds.push(v as u32);
                                } else {
                                    break;
                                }
                            }
                            fp = e;
                        }
                        _ => {
                            if skip_pb_field(feat, &mut fp, fwt).is_none() {
                                break;
                            }
                        }
                    }
                }

                let paths = decode_mvt_geom(&geom_cmds);
                if paths.is_empty() {
                    continue;
                }

                let (feat_lat, feat_lon, dist_m, area_m2) = if point_in_poly_only {
                    if gtype != 3 || !point_in_rings(qpx, qpy, &paths) {
                        continue;
                    }
                    // Shoelace signed area in pixel^2 -> m^2
                    let mut area_px2 = 0.0;
                    for ring in &paths {
                        let mut a = 0.0;
                        for w in ring.windows(2) {
                            a += w[0].0 * w[1].1 - w[1].0 * w[0].1;
                        }
                        area_px2 += a * 0.5;
                    }
                    (q_lat, q_lon, 0.0, area_px2.abs() * m_per_px * m_per_px)
                } else {
                    match gtype {
                        1 => {
                            // Point
                            let (px, py) = paths[0][0];
                            let (lon, lat) = tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                            let d = haversine_m(q_lat, q_lon, lat, lon);
                            if d > radius_m {
                                continue;
                            }
                            (lat, lon, d, 0.0)
                        }
                        2 => {
                            // LineString: closest vertex + bbox center
                            let (mut minx, mut maxx, mut miny, mut maxy) =
                                (f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY);
                            let mut best_d = f64::INFINITY;
                            let mut best_pt = (q_lat, q_lon);
                            for line in &paths {
                                for &(px, py) in line {
                                    minx = minx.min(px);
                                    maxx = maxx.max(px);
                                    miny = miny.min(py);
                                    maxy = maxy.max(py);
                                    let (lon, lat) = tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                                    let d = haversine_m(q_lat, q_lon, lat, lon);
                                    if d < best_d {
                                        best_d = d;
                                        best_pt = (lat, lon);
                                    }
                                }
                            }
                            if best_d > radius_m {
                                continue;
                            }
                            let _ = (minx, maxx, miny, maxy);
                            (best_pt.0, best_pt.1, best_d, 0.0)
                        }
                        3 => {
                            // Polygon: bbox center + shoelace area
                            let (mut minx, mut maxx, mut miny, mut maxy) =
                                (f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY);
                            let mut area_px2 = 0.0;
                            for ring in &paths {
                                let mut a = 0.0;
                                for w in ring.windows(2) {
                                    a += w[0].0 * w[1].1 - w[1].0 * w[0].1;
                                }
                                area_px2 += a * 0.5;
                                for &(px, py) in ring {
                                    minx = minx.min(px);
                                    maxx = maxx.max(px);
                                    miny = miny.min(py);
                                    maxy = maxy.max(py);
                                }
                            }
                            let cx = (minx + maxx) * 0.5;
                            let cy = (miny + maxy) * 0.5;
                            let (lon, lat) = tile_pixel_to_lonlat(z, tx, ty, cx, cy, extent);
                            let d = if point_in_rings(qpx, qpy, &paths) {
                                0.0
                            } else {
                                haversine_m(q_lat, q_lon, lat, lon)
                            };
                            if d > radius_m {
                                continue;
                            }
                            (lat, lon, d, area_px2.abs() * m_per_px * m_per_px)
                        }
                        _ => continue,
                    }
                };

                let mut props = Vec::with_capacity(tags.len() / 2);
                for pair in tags.chunks_exact(2) {
                    if let (Some(k), Some(Some(v))) = (keys.get(pair[0]), vals.get(pair[1])) {
                        props.push((k.clone(), v.clone()));
                    }
                }
                out.push(DecodedFeature {
                    layer: name.clone(),
                    lat: feat_lat,
                    lon: feat_lon,
                    distance_m: dist_m,
                    area_m2,
                    props,
                });
            }
        } else if skip_pb_field(mvt, &mut pos, wt).is_none() {
            break;
        }
    }
}

type DirEntry = (u64, u64, u64, u64);

async fn fetch_tiles_dedup_async(
    url: &str,
    root_entries: &[DirEntry],
    leaf_off: u64,
    tile_off: u64,
    internal_comp: u8,
    tile_comp: u8,
    tiles: &[(u8, u64, u64)],
    pm_cache: &Path,
) -> Result<Vec<(u8, u64, u64, Vec<u8>)>, String> {
    // Pass 1: resolve all unique leaf directories in parallel (many adjacent tiles
    // share the same 1-3 leaf directories).
    let mut tile_locs: Vec<(u8, u64, u64, Option<(bool, u64, u64)>)> = tiles
        .iter()
        .map(|&(z, tx, ty)| {
            let tid = zxy_to_tile_id(z, tx, ty);
            (z, tx, ty, find_in_dir(root_entries, tid))
        })
        .collect();

    let sem = Arc::new(Semaphore::new(MAX_CONCURRENT_TILE_FETCHES));

    for _depth in 0..4 {
        let mut unique_leaves: HashSet<(u64, u64)> = HashSet::new();
        for &(_, _, _, loc) in &tile_locs {
            if let Some((true, loff, llen)) = loc {
                unique_leaves.insert((loff, llen));
            }
        }
        if unique_leaves.is_empty() {
            break;
        }
        let mut leaf_tasks = Vec::with_capacity(unique_leaves.len());
        for (loff, llen) in unique_leaves {
            let u = url.to_string();
            let leaf_path = pm_cache.join(format!("leaf_{loff}_{llen}.bin"));
            let s = sem.clone();
            leaf_tasks.push(tokio::spawn(async move {
                let _permit = s.acquire().await.map_err(|e| e.to_string())?;
                let raw = fetch_cached_range(&u, leaf_off + loff, llen, &leaf_path).await?;
                let dec = if internal_comp == 2 { gunzip(&raw)? } else { raw };
                let entries = decode_dir(&dec)?;
                Ok::<((u64, u64), Vec<DirEntry>), String>(((loff, llen), entries))
            }));
        }
        let mut leaf_map: HashMap<(u64, u64), Vec<DirEntry>> = HashMap::new();
        for t in leaf_tasks {
            let (k, entries) = t.await.map_err(|e| format!("join: {e}"))??;
            leaf_map.insert(k, entries);
        }
        for (z, tx, ty, loc) in &mut tile_locs {
            if let Some((true, loff, llen)) = *loc {
                if let Some(entries) = leaf_map.get(&(loff, llen)) {
                    *loc = find_in_dir(entries, zxy_to_tile_id(*z, *tx, *ty));
                } else {
                    *loc = None;
                }
            }
        }
    }

    // Pass 2: serve cached tiles from disk, and coalesce Hilbert-contiguous
    // uncached tiles (gap <= 64 KiB, max chunk <= 2 MiB) into ~10x fewer HTTP
    // Range GETs across the 4-connection hedged pool.
    let mut out: Vec<(u8, u64, u64, Vec<u8>)> = Vec::with_capacity(tile_locs.len());
    // (abs_offset, length, z, tx, ty, cache_path)
    let mut missing: Vec<(u64, u64, u8, u64, u64, PathBuf)> = Vec::new();
    for (z, tx, ty, loc) in tile_locs {
        if let Some((false, toff, tlen)) = loc {
            let tile_path = pm_cache.join(format!("t_{z}_{tx}_{ty}.mvt"));
            if let Ok(raw) = fs::read(&tile_path) {
                if !raw.is_empty() {
                    let mvt = if tile_comp == 2 { gunzip(&raw)? } else { raw };
                    out.push((z, tx, ty, mvt));
                    continue;
                }
            }
            missing.push((tile_off + toff, tlen, z, tx, ty, tile_path));
        }
    }

    if !missing.is_empty() {
        missing.sort_by_key(|m| m.0);
        const TILE_GAP_BYTES: u64 = 64 * 1024;
        const MAX_CHUNK_BYTES: u64 = 2 * 1024 * 1024;
        let mut chunks: Vec<(u64, u64, Vec<(u64, u64, u8, u64, u64, PathBuf)>)> = Vec::new();
        for item in missing {
            let (off, len) = (item.0, item.1);
            let end = off + len;
            if let Some(last) = chunks.last_mut() {
                let new_end = last.1.max(end);
                if off <= last.1 + TILE_GAP_BYTES && new_end - last.0 <= MAX_CHUNK_BYTES {
                    last.1 = new_end;
                    last.2.push(item);
                    continue;
                }
            }
            chunks.push((off, end, vec![item]));
        }

        let _ = fs::create_dir_all(pm_cache);
        let mut chunk_tasks = Vec::with_capacity(chunks.len());
        for (cstart, cend, items) in chunks {
            let u = url.to_string();
            let s = sem.clone();
            chunk_tasks.push(tokio::spawn(async move {
                let _permit = s.acquire().await.map_err(|e| e.to_string())?;
                let range_hdr = format!("bytes={cstart}-{}", cend - 1);
                let (buf, _) = get_range_hedged(client(), &u, &range_hdr).await?;
                let mut decoded = Vec::with_capacity(items.len());
                for (off, len, z, tx, ty, tile_path) in items {
                    let rel = (off - cstart) as usize;
                    let slice = buf
                        .get(rel..rel + len as usize)
                        .ok_or_else(|| "coalesced PMTiles slice out of bounds".to_string())?;
                    let seq = PM_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
                    let tmp = tile_path.with_extension(format!("tmp.{seq}"));
                    if fs::write(&tmp, slice).is_ok() {
                        let _ = fs::rename(&tmp, &tile_path);
                    }
                    let mvt = if tile_comp == 2 {
                        gunzip(slice)?
                    } else {
                        slice.to_vec()
                    };
                    decoded.push((z, tx, ty, mvt));
                }
                Ok::<Vec<(u8, u64, u64, Vec<u8>)>, String>(decoded)
            }));
        }

        for t in chunk_tasks {
            out.extend(t.await.map_err(|e| format!("join: {e}"))??);
        }
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
async fn query_pmtiles_async(
    url: String,
    root_bytes: Vec<u8>,
    layers: Vec<String>,
    lat: f64,
    lon: f64,
    radius_m: f64,
    point_in_poly_only: bool,
    cache_dir: PathBuf,
) -> Result<Option<Vec<DecodedFeature>>, String> {
    if root_bytes.len() < 127 || &root_bytes[..7] != b"PMTiles" {
        return Err("invalid pmroot bytes".to_string());
    }
    let u64_at = |o: usize| u64::from_le_bytes(root_bytes[o..o + 8].try_into().unwrap());
    let root_off = u64_at(8) as usize;
    let root_len = u64_at(16) as usize;
    let leaf_off = u64_at(40);
    let tile_off = u64_at(56);
    let internal_comp = root_bytes[97];
    let tile_comp = root_bytes[98];
    let max_z = root_bytes[101];

    let root_raw = root_bytes
        .get(root_off..root_off + root_len)
        .ok_or("root dir out of bounds")?;
    let root_dec = if internal_comp == 2 {
        gunzip(root_raw)?
    } else {
        root_raw.to_vec()
    };
    let root_entries = decode_dir(&root_dec)?;

    // Determine all (z, x, y) tiles covering (lat, lon, radius_m)
    let tiles: Vec<(u8, u64, u64)> = if point_in_poly_only || radius_m <= 0.0 {
        let (xf, yf) = lonlat_to_tile_f(lon, lat, max_z);
        vec![(max_z, xf.floor() as u64, yf.floor() as u64)]
    } else {
        let dlat = radius_m / 111_320.0;
        let dlon = radius_m / (111_320.0 * lat.to_radians().cos().abs().max(1e-6));
        if lon - dlon < -180.0 || lon + dlon > 180.0 {
            return Ok(None);
        }
        let (x0f, y1f) = lonlat_to_tile_f(lon - dlon, lat - dlat, max_z);
        let (x1f, y0f) = lonlat_to_tile_f(lon + dlon, lat + dlat, max_z);
        let (x0, x1) = (x0f.floor() as u64, x1f.floor() as u64);
        let (y0, y1) = (y0f.floor() as u64, y1f.floor() as u64);
        let count = ((x1 - x0 + 1) * (y1 - y0 + 1)) as usize;
        if count > MAX_TILES_PER_QUERY {
            return Ok(None);
        }
        let mut t = Vec::with_capacity(count);
        for x in x0..=x1 {
            for y in y0..=y1 {
                t.push((max_z, x, y));
            }
        }
        t
    };

    let url_hash = sha256_hex16(&url);
    let pm_cache = cache_dir.join("pmtiles").join(&url_hash);

    let fetched_tiles = fetch_tiles_dedup_async(
        &url,
        &root_entries,
        leaf_off,
        tile_off,
        internal_comp,
        tile_comp,
        &tiles,
        &pm_cache,
    )
    .await?;

    let mut raw_out: Vec<DecodedFeature> = Vec::new();
    for (z, tx, ty, mvt) in fetched_tiles {
        decode_mvt_tile(
            &mvt,
            z,
            tx,
            ty,
            &layers,
            lat,
            lon,
            radius_m,
            point_in_poly_only,
            &mut raw_out,
        );
    }

    // Deduplicate across tile seams by (layer, id) keeping closest instance
    let mut seen: HashMap<(String, String), usize> = HashMap::new();
    let mut deduped: Vec<DecodedFeature> = Vec::with_capacity(raw_out.len());
    for feat in raw_out {
        let id_opt = feat.props.iter().find_map(|(k, v)| {
            if k == "id" {
                if let PropVal::Str(s) = v {
                    return Some(s.clone());
                }
            }
            None
        });
        if let Some(id) = id_opt {
            let key = (feat.layer.clone(), id);
            if let Some(&idx) = seen.get(&key) {
                if feat.distance_m < deduped[idx].distance_m {
                    deduped[idx] = feat;
                }
                continue;
            }
            seen.insert(key, deduped.len());
        }
        deduped.push(feat);
    }

    Ok(Some(deduped))
}

#[allow(clippy::too_many_arguments)]
pub fn query_pmtiles(
    url: String,
    root_bytes: Vec<u8>,
    layers: Vec<String>,
    lat: f64,
    lon: f64,
    radius_m: f64,
    point_in_poly_only: bool,
    cache_dir: String,
) -> Result<Option<Vec<DecodedFeature>>, String> {
    runtime().block_on(query_pmtiles_async(
        url,
        root_bytes,
        layers,
        lat,
        lon,
        radius_m,
        point_in_poly_only,
        PathBuf::from(cache_dir),
    ))
}

// --- PMTiles direct routing graph builder (transportation.pmtiles) ---

pub type PmGraphResult = (
    Vec<String>,
    Vec<f64>,
    Vec<f64>,
    Vec<u32>,
    Vec<u32>,
    Vec<f64>,
    Vec<f64>,
    Vec<bool>,
    Vec<Option<String>>,
);

fn drive_class_speed_m_s(cls: Option<&str>) -> f64 {
    match cls {
        Some("motorway") => 27.0,
        Some("motorway_link") => 20.0,
        Some("trunk") => 24.0,
        Some("trunk_link") => 18.0,
        Some("primary") => 13.0,
        Some("primary_link") => 11.0,
        Some("secondary") => 11.0,
        Some("secondary_link") => 9.0,
        Some("tertiary") => 9.0,
        Some("tertiary_link") => 8.0,
        Some("residential") => 8.0,
        Some("living_street") => 4.0,
        Some("service") => 5.0,
        Some("unclassified") => 8.0,
        _ => 8.0,
    }
}

fn parse_speed_limit_m_s(raw: &str) -> Option<f64> {
    let val: serde_json::Value = serde_json::from_str(raw).ok()?;
    let arr = val.as_array()?;
    let mut best: Option<f64> = None;
    for entry in arr {
        let Some(ms) = entry.get("max_speed") else {
            continue;
        };
        let Some(v) = ms.get("value").and_then(|x| x.as_f64()) else {
            continue;
        };
        let unit = ms.get("unit").and_then(|x| x.as_str()).unwrap_or("km/h");
        let m_s = match unit {
            "mph" => v * 0.44704,
            "km/h" | "kph" => v / 3.6,
            "m/s" => v,
            _ => v / 3.6,
        };
        if m_s > 0.0 && best.map_or(true, |b| m_s < b) {
            best = Some(m_s);
        }
    }
    best
}

fn parse_oneway_allowed(raw: &str, mode: &str) -> (bool, bool) {
    if mode == "walk" {
        return (true, true);
    }
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return (true, true);
    };
    let Some(arr) = val.as_array() else {
        return (true, true);
    };
    let mode_matches = |when: &serde_json::Value| -> bool {
        let Some(modes) = when.get("mode").and_then(|m| m.as_array()) else {
            return true;
        };
        if modes.is_empty() {
            return true;
        }
        modes.iter().any(|m| {
            let Some(s) = m.as_str() else { return false };
            match mode {
                "drive" => matches!(s, "vehicle" | "motor_vehicle" | "car"),
                "cycle" => matches!(s, "vehicle" | "bicycle"),
                _ => false,
            }
        })
    };
    let covers_whole = |entry: &serde_json::Value| -> bool {
        let Some(b) = entry.get("between").and_then(|x| x.as_array()) else {
            return true;
        };
        if b.len() != 2 {
            return true;
        }
        let s = b[0].as_f64().unwrap_or(0.0);
        let e = b[1].as_f64().unwrap_or(1.0);
        s <= 0.01 && e >= 0.99
    };
    let is_cond = |when: &serde_json::Value| -> bool {
        when.get("during").is_some()
            || when.get("using").is_some()
            || when.get("recognized").is_some()
            || when.get("vehicle").is_some()
    };

    let empty = serde_json::Value::Null;
    let mut applicable: Vec<(&str, &serde_json::Value, bool)> = Vec::new();
    for entry in arr {
        let Some(at) = entry.get("access_type").and_then(|x| x.as_str()) else {
            continue;
        };
        if !matches!(at, "denied" | "allowed" | "designated") {
            continue;
        }
        let when = entry.get("when").unwrap_or(&empty);
        if !mode_matches(when) || !covers_whole(entry) {
            continue;
        }
        applicable.push((at, when, is_cond(when)));
    }
    if applicable.iter().any(|&(_, _, c)| !c) {
        applicable.retain(|&(_, _, c)| !c);
    }
    let (mut fwd, mut bwd) = (true, true);
    for (at, when, _) in &applicable {
        if *at != "denied" {
            continue;
        }
        match when.get("heading").and_then(|h| h.as_str()) {
            Some("forward") => fwd = false,
            Some("backward") => bwd = false,
            _ => {
                fwd = false;
                bwd = false;
            }
        }
    }
    for (at, when, _) in &applicable {
        if !matches!(*at, "allowed" | "designated") {
            continue;
        }
        match when.get("heading").and_then(|h| h.as_str()) {
            Some("forward") => fwd = true,
            Some("backward") => bwd = true,
            _ => {
                fwd = true;
                bwd = true;
            }
        }
    }
    (fwd, bwd)
}

fn decode_transport_tile(
    mvt: &[u8],
    z: u8,
    tx: u64,
    ty: u64,
    excluded: &HashSet<String>,
    connectors: &mut HashMap<String, (f64, f64)>,
    seen_segs: &mut HashSet<String>,
    segments: &mut Vec<(Vec<String>, Option<String>, Option<String>, Option<String>, Option<String>)>,
) {
    let mut pos = 0;
    while pos < mvt.len() {
        let Some(tag) = read_varint(mvt, &mut pos) else {
            break;
        };
        let field = tag >> 3;
        let wt = tag & 7;
        if field == 3 && wt == 2 {
            let Some(len) = read_varint(mvt, &mut pos) else {
                break;
            };
            let end = (pos + len as usize).min(mvt.len());
            let layer_bytes = &mvt[pos..end];
            pos = end;

            let mut lp = 0;
            let mut name = String::new();
            let mut extent: f64 = 4096.0;
            let mut keys: Vec<String> = Vec::new();
            let mut vals: Vec<Option<String>> = Vec::new();
            let mut raw_features: Vec<&[u8]> = Vec::new();

            while lp < layer_bytes.len() {
                let Some(lt) = read_varint(layer_bytes, &mut lp) else {
                    break;
                };
                let lf = lt >> 3;
                let lwt = lt & 7;
                match (lf, lwt) {
                    (1, 2) => {
                        let Some(n) = read_varint(layer_bytes, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_bytes.len());
                        name = String::from_utf8_lossy(&layer_bytes[lp..e]).into_owned();
                        lp = e;
                    }
                    (2, 2) => {
                        let Some(n) = read_varint(layer_bytes, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_bytes.len());
                        raw_features.push(&layer_bytes[lp..e]);
                        lp = e;
                    }
                    (3, 2) => {
                        let Some(n) = read_varint(layer_bytes, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_bytes.len());
                        keys.push(String::from_utf8_lossy(&layer_bytes[lp..e]).into_owned());
                        lp = e;
                    }
                    (4, 2) => {
                        let Some(n) = read_varint(layer_bytes, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_bytes.len());
                        let vb = &layer_bytes[lp..e];
                        let mut vp = 0;
                        let mut sval: Option<String> = None;
                        while vp < vb.len() {
                            let Some(vt) = read_varint(vb, &mut vp) else {
                                break;
                            };
                            if (vt >> 3) == 1 && (vt & 7) == 2 {
                                if let Some(sn) = read_varint(vb, &mut vp) {
                                    let se = (vp + sn as usize).min(vb.len());
                                    sval = Some(String::from_utf8_lossy(&vb[vp..se]).into_owned());
                                    break;
                                }
                            } else if skip_pb_field(vb, &mut vp, vt & 7).is_none() {
                                break;
                            }
                        }
                        vals.push(sval);
                        lp = e;
                    }
                    (5, 0) => {
                        if let Some(v) = read_varint(layer_bytes, &mut lp) {
                            extent = v as f64;
                        }
                    }
                    _ => {
                        if skip_pb_field(layer_bytes, &mut lp, lwt).is_none() {
                            break;
                        }
                    }
                }
            }

            let is_conn = name == "connector";
            let is_seg = name == "segment";
            if !is_conn && !is_seg {
                continue;
            }

            for feat in raw_features {
                let mut fp = 0;
                let mut tags: Vec<usize> = Vec::new();
                let mut geom_cmds: Vec<u32> = Vec::new();
                while fp < feat.len() {
                    let Some(ft) = read_varint(feat, &mut fp) else {
                        break;
                    };
                    let ff = ft >> 3;
                    let fwt = ft & 7;
                    match (ff, fwt) {
                        (2, 2) => {
                            let Some(n) = read_varint(feat, &mut fp) else {
                                break;
                            };
                            let e = (fp + n as usize).min(feat.len());
                            let mut tp = fp;
                            while tp < e {
                                if let Some(v) = read_varint(feat, &mut tp) {
                                    tags.push(v as usize);
                                } else {
                                    break;
                                }
                            }
                            fp = e;
                        }
                        (4, 2) if is_conn || z < 14 => {
                            let Some(n) = read_varint(feat, &mut fp) else {
                                break;
                            };
                            let e = (fp + n as usize).min(feat.len());
                            let mut gp = fp;
                            while gp < e {
                                if let Some(v) = read_varint(feat, &mut gp) {
                                    geom_cmds.push(v as u32);
                                } else {
                                    break;
                                }
                            }
                            fp = e;
                        }
                        _ => {
                            if skip_pb_field(feat, &mut fp, fwt).is_none() {
                                break;
                            }
                        }
                    }
                }

                if is_conn {
                    let mut id: Option<&str> = None;
                    for pair in tags.chunks_exact(2) {
                        if keys.get(pair[0]).map(|s| s.as_str()) == Some("id") {
                            if let Some(Some(v)) = vals.get(pair[1]) {
                                id = Some(v.as_str());
                                break;
                            }
                        }
                    }
                    if let Some(cid) = id {
                        if !connectors.contains_key(cid) {
                            let paths = decode_mvt_geom(&geom_cmds);
                            if let Some(pt) = paths.first().and_then(|p| p.first()) {
                                let (lon, lat) = tile_pixel_to_lonlat(z, tx, ty, pt.0, pt.1, extent);
                                connectors.insert(cid.to_string(), (lat, lon));
                            }
                        }
                    }
                } else {
                    let mut id: Option<&str> = None;
                    let mut subtype: Option<&str> = None;
                    let mut cls: Option<&str> = None;
                    let mut conns_json: Option<&str> = None;
                    let mut access_json: Option<&str> = None;
                    let mut speed_json: Option<&str> = None;
                    let mut pname: Option<&str> = None;
                    for pair in tags.chunks_exact(2) {
                        let Some(k) = keys.get(pair[0]).map(|s| s.as_str()) else {
                            continue;
                        };
                        let Some(Some(v)) = vals.get(pair[1]) else {
                            continue;
                        };
                        match k {
                            "id" => id = Some(v.as_str()),
                            "subtype" => subtype = Some(v.as_str()),
                            "class" => cls = Some(v.as_str()),
                            "connectors" => conns_json = Some(v.as_str()),
                            "access_restrictions" => access_json = Some(v.as_str()),
                            "speed_limits" => speed_json = Some(v.as_str()),
                            "@name" => pname = Some(v.as_str()),
                            _ => {}
                        }
                    }
                    if subtype != Some("road") {
                        continue;
                    }
                    if let Some(c) = cls {
                        if excluded.contains(c) {
                            continue;
                        }
                    }
                    let Some(seg_id) = id else { continue };
                    if !seen_segs.insert(seg_id.to_string()) {
                        continue;
                    }
                    let Some(cj) = conns_json else { continue };
                    let mut cids: Vec<String> = Vec::new();
                    let mut ats: Vec<f64> = Vec::new();
                    let needle = "\"connector_id\":\"";
                    let mut rest = cj;
                    while let Some(idx) = rest.find(needle) {
                        let after = &rest[idx + needle.len()..];
                        if let Some(end_q) = after.find('"') {
                            cids.push(after[..end_q].to_string());
                            let tail = &after[end_q + 1..];
                            let at_val = if z < 14 {
                                tail.find("\"at\":").and_then(|ai| {
                                    let s = &tail[ai + 5..];
                                    let end_num = s
                                        .find(|c: char| !matches!(c, '0'..='9' | '.' | '-' | 'e' | 'E' | '+'))
                                        .unwrap_or(s.len());
                                    s[..end_num].parse::<f64>().ok()
                                }).unwrap_or(0.0)
                            } else {
                                0.0
                            };
                            ats.push(at_val.clamp(0.0, 1.0));
                            rest = tail;
                        } else {
                            break;
                        }
                    }
                    if cids.len() < 2 {
                        continue;
                    }
                    // At z < 14, Overture omits the `connector` point layer; recover exact
                    // connector coordinates by interpolating `at` along the segment LineString.
                    if z < 14 && !geom_cmds.is_empty() {
                        let paths = decode_mvt_geom(&geom_cmds);
                        if let Some(line) = paths.first() {
                            if line.len() >= 2 {
                                let mut pts: Vec<(f64, f64)> = Vec::with_capacity(line.len());
                                for &(px, py) in line {
                                    let (lo, la) = tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                                    pts.push((la, lo));
                                }
                                let mut cum: Vec<f64> = Vec::with_capacity(pts.len());
                                cum.push(0.0);
                                for w in pts.windows(2) {
                                    let d = haversine_m(w[0].0, w[0].1, w[1].0, w[1].1);
                                    cum.push(cum.last().copied().unwrap_or(0.0) + d);
                                }
                                let total = *cum.last().unwrap_or(&0.0);
                                for (cid, &at) in cids.iter().zip(ats.iter()) {
                                    if connectors.contains_key(cid) {
                                        continue;
                                    }
                                    let target = at * total;
                                    let mut pos_pt = pts[0];
                                    if at >= 1.0 || total <= 0.0 {
                                        pos_pt = *pts.last().unwrap();
                                    } else if at > 0.0 {
                                        let mut idx = 1usize;
                                        while idx + 1 < cum.len() && cum[idx] < target {
                                            idx += 1;
                                        }
                                        let seg_len = cum[idx] - cum[idx - 1];
                                        let frac = if seg_len > 0.0 {
                                            ((target - cum[idx - 1]) / seg_len).clamp(0.0, 1.0)
                                        } else {
                                            0.0
                                        };
                                        let (la0, lo0) = pts[idx - 1];
                                        let (la1, lo1) = pts[idx];
                                        pos_pt = (la0 + frac * (la1 - la0), lo0 + frac * (lo1 - lo0));
                                    }
                                    connectors.insert(cid.clone(), pos_pt);
                                }
                            }
                        }
                    }
                    segments.push((
                        cids,
                        cls.map(|s| s.to_string()),
                        access_json.map(|s| s.to_string()),
                        speed_json.map(|s| s.to_string()),
                        pname.map(|s| s.to_string()),
                    ));
                }
            }
        } else if skip_pb_field(mvt, &mut pos, wt).is_none() {
            break;
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn build_graph_pmtiles_async(
    url: String,
    root_bytes: Vec<u8>,
    lat: f64,
    lon: f64,
    radius_m: f64,
    excluded_classes: Vec<String>,
    mode: String,
    respects_oneway: bool,
    bake_time: bool,
    cache_dir: PathBuf,
    max_tiles: usize,
) -> Result<Option<PmGraphResult>, String> {
    if root_bytes.len() < 127 || &root_bytes[..7] != b"PMTiles" {
        return Err("invalid pmroot bytes".to_string());
    }
    let u64_at = |o: usize| u64::from_le_bytes(root_bytes[o..o + 8].try_into().unwrap());
    let root_off = u64_at(8) as usize;
    let root_len = u64_at(16) as usize;
    let leaf_off = u64_at(40);
    let tile_off = u64_at(56);
    let internal_comp = root_bytes[97];
    let tile_comp = root_bytes[98];
    let max_z = root_bytes[101];
    let use_z = max_z;

    let dlat = radius_m / 111_320.0;
    let dlon = radius_m / (111_320.0 * lat.to_radians().cos().abs().max(1e-6));
    if lon - dlon < -180.0 || lon + dlon > 180.0 {
        return Ok(None);
    }
    let (x0f, y1f) = lonlat_to_tile_f(lon - dlon, lat - dlat, use_z);
    let (x1f, y0f) = lonlat_to_tile_f(lon + dlon, lat + dlat, use_z);
    let (x0, x1) = (x0f.floor() as u64, x1f.floor() as u64);
    let (y0, y1) = (y0f.floor() as u64, y1f.floor() as u64);
    let mut tiles = Vec::new();
    for x in x0..=x1 {
        for y in y0..=y1 {
            // Exact tile lon/lat bounds; skip corner tiles outside the query circle.
            let (lon_w, lat_n) = tile_pixel_to_lonlat(use_z, x, y, 0.0, 0.0, 1.0);
            let (lon_e, lat_s) = tile_pixel_to_lonlat(use_z, x, y, 1.0, 1.0, 1.0);
            let clat = lat.clamp(lat_s, lat_n);
            let clon = lon.clamp(lon_w, lon_e);
            if haversine_m(lat, lon, clat, clon) <= radius_m {
                tiles.push((use_z, x, y));
            }
        }
    }
    if tiles.len() > max_tiles {
        return Ok(None);
    }

    let root_raw = root_bytes
        .get(root_off..root_off + root_len)
        .ok_or("root dir out of bounds")?;
    let root_dec = if internal_comp == 2 {
        gunzip(root_raw)?
    } else {
        root_raw.to_vec()
    };
    let root_entries = decode_dir(&root_dec)?;

    let url_hash = sha256_hex16(&url);
    let pm_cache = cache_dir.join("pmtiles").join(&url_hash);
    let fetched = fetch_tiles_dedup_async(
        &url,
        &root_entries,
        leaf_off,
        tile_off,
        internal_comp,
        tile_comp,
        &tiles,
        &pm_cache,
    )
    .await?;

    let excluded: HashSet<String> = excluded_classes.into_iter().collect();
    let mut connectors: HashMap<String, (f64, f64)> = HashMap::new();
    let mut seen_segs: HashSet<String> = HashSet::new();
    let mut segments = Vec::new();

    if fetched.len() >= 16 {
        let n_threads = std::thread::available_parallelism()
            .map(|n| n.get().min(8))
            .unwrap_or(4);
        let chunk_sz = (fetched.len() + n_threads - 1) / n_threads;
        let partials: Vec<_> = std::thread::scope(|s| {
            let mut handles = Vec::new();
            for chunk in fetched.chunks(chunk_sz) {
                let excl_ref = &excluded;
                handles.push(s.spawn(move || {
                    let mut c = HashMap::new();
                    let mut ss = HashSet::new();
                    let mut segs = Vec::new();
                    for (z, tx, ty, mvt) in chunk {
                        decode_transport_tile(mvt, *z, *tx, *ty, excl_ref, &mut c, &mut ss, &mut segs);
                    }
                    (c, segs)
                }));
            }
            handles.into_iter().map(|h| h.join().unwrap()).collect()
        });
        for (c, segs) in partials {
            connectors.extend(c);
            for seg in segs {
                // Cross-chunk dedup by first+last connector_id + len is unnecessary if we keep id;
                // segments from adjacent tiles are rare, and Graph.add_edge deduplicates or keeps both.
                segments.push(seg);
            }
        }
    } else {
        for (z, tx, ty, mvt) in fetched {
            decode_transport_tile(
                &mvt,
                z,
                tx,
                ty,
                &excluded,
                &mut connectors,
                &mut seen_segs,
                &mut segments,
            );
        }
    }

    let mut node_index: HashMap<String, u32> = HashMap::new();
    let mut node_ids: Vec<String> = Vec::new();
    let mut lats: Vec<f64> = Vec::new();
    let mut lons: Vec<f64> = Vec::new();
    let mut edge_a: Vec<u32> = Vec::new();
    let mut edge_b: Vec<u32> = Vec::new();
    let mut weights: Vec<f64> = Vec::new();
    let mut lengths: Vec<f64> = Vec::new();
    let mut directed: Vec<bool> = Vec::new();
    let mut edge_names: Vec<Option<String>> = Vec::new();

    let mut get_node = |cid: &str, lat_c: f64, lon_c: f64| -> u32 {
        if let Some(&idx) = node_index.get(cid) {
            return idx;
        }
        let idx = node_ids.len() as u32;
        node_index.insert(cid.to_string(), idx);
        node_ids.push(cid.to_string());
        lats.push(lat_c);
        lons.push(lon_c);
        idx
    };

    for (cids, cls, access_json, speed_json, pname) in segments {
        let (fwd, bwd) = if respects_oneway {
            access_json
                .as_deref()
                .map_or((true, true), |aj| parse_oneway_allowed(aj, &mode))
        } else {
            (true, true)
        };
        if !fwd && !bwd {
            continue;
        }
        let speed = if bake_time {
            speed_json
                .as_deref()
                .and_then(parse_speed_limit_m_s)
                .unwrap_or_else(|| drive_class_speed_m_s(cls.as_deref()))
        } else {
            1.0
        };
        for w in cids.windows(2) {
            let (Some(&(lat_a, lon_a)), Some(&(lat_b, lon_b))) =
                (connectors.get(&w[0]), connectors.get(&w[1]))
            else {
                continue;
            };
            let na = get_node(&w[0], lat_a, lon_a);
            let nb = get_node(&w[1], lat_b, lon_b);
            if na == nb {
                continue;
            }
            let len_m = haversine_m(lat_a, lon_a, lat_b, lon_b);
            let wt = len_m / speed;
            if fwd && bwd {
                edge_a.push(na);
                edge_b.push(nb);
                weights.push(wt);
                lengths.push(len_m);
                directed.push(false);
                edge_names.push(pname.clone());
            } else if fwd {
                edge_a.push(na);
                edge_b.push(nb);
                weights.push(wt);
                lengths.push(len_m);
                directed.push(true);
                edge_names.push(pname.clone());
            } else {
                edge_a.push(nb);
                edge_b.push(na);
                weights.push(wt);
                lengths.push(len_m);
                directed.push(true);
                edge_names.push(pname.clone());
            }
        }
    }

    Ok(Some((
        node_ids, lats, lons, edge_a, edge_b, weights, lengths, directed, edge_names,
    )))
}

#[allow(clippy::too_many_arguments)]
pub fn build_graph_pmtiles(
    url: String,
    root_bytes: Vec<u8>,
    lat: f64,
    lon: f64,
    radius_m: f64,
    excluded_classes: Vec<String>,
    mode: String,
    respects_oneway: bool,
    bake_time: bool,
    cache_dir: String,
    max_tiles: usize,
) -> Result<Option<PmGraphResult>, String> {
    runtime().block_on(build_graph_pmtiles_async(
        url,
        root_bytes,
        lat,
        lon,
        radius_m,
        excluded_classes,
        mode,
        respects_oneway,
        bake_time,
        PathBuf::from(cache_dir),
        max_tiles,
    ))
}

#[allow(clippy::too_many_arguments)]
pub fn isochrone_pmtiles(
    url: String,
    root_bytes: Vec<u8>,
    lat: f64,
    lon: f64,
    radius_m: f64,
    excluded_classes: Vec<String>,
    mode: String,
    respects_oneway: bool,
    bake_time: bool,
    max_seconds: f64,
    dijkstra_speed: f64,
    cache_dir: String,
    max_tiles: usize,
) -> Result<Option<(usize, Vec<(f64, f64)>)>, String> {
    let Some((_node_ids, lats, lons, edge_a, edge_b, weights, _lengths, directed, _names)) =
        runtime().block_on(build_graph_pmtiles_async(
            url,
            root_bytes,
            lat,
            lon,
            radius_m,
            excluded_classes,
            mode,
            respects_oneway,
            bake_time,
            PathBuf::from(cache_dir),
            max_tiles,
        ))?
    else {
        return Ok(None);
    };

    let n = lats.len();
    if n == 0 {
        return Ok(Some((0, Vec::new())));
    }

    // Build compact adjacency list and undirected neighbor list
    let mut adj: Vec<Vec<(u32, f64)>> = vec![Vec::new(); n];
    let mut undir: Vec<Vec<u32>> = vec![Vec::new(); n];
    for i in 0..edge_a.len() {
        let a = edge_a[i] as usize;
        let b = edge_b[i] as usize;
        let w = weights[i] / dijkstra_speed;
        adj[a].push((b as u32, w));
        undir[a].push(b as u32);
        undir[b].push(a as u32);
        if !directed[i] {
            adj[b].push((a as u32, w));
        }
    }

    // Snap to nearest node in a connected component of >= 20 nodes (fast bounded BFS)
    let mut by_dist: Vec<(f64, usize)> = (0..n)
        .map(|i| (haversine_m(lat, lon, lats[i], lons[i]), i))
        .collect();
    by_dist.sort_by(|a, b| a.0.total_cmp(&b.0));

    let min_comp = 20.min(n);
    let mut source: Option<usize> = None;
    let mut visited_stamp = vec![0u32; n];
    let mut stamp = 0u32;
    let mut queue: Vec<usize> = Vec::with_capacity(min_comp + 4);
    for &(d, cand) in by_dist.iter().take(64) {
        if d > 1500.0 && source.is_some() {
            break;
        }
        stamp += 1;
        queue.clear();
        queue.push(cand);
        visited_stamp[cand] = stamp;
        let mut qi = 0;
        while qi < queue.len() && queue.len() < min_comp {
            let u = queue[qi];
            qi += 1;
            for &v in &undir[u] {
                let vi = v as usize;
                if visited_stamp[vi] != stamp {
                    visited_stamp[vi] = stamp;
                    queue.push(vi);
                }
            }
        }
        if queue.len() >= min_comp {
            source = Some(cand);
            break;
        }
    }
    let src = source.unwrap_or(by_dist[0].1);

    // Dijkstra from src up to max_seconds
    use std::cmp::Ordering;
    use std::collections::BinaryHeap;

    #[derive(Copy, Clone)]
    struct State {
        cost: f64,
        node: usize,
    }
    impl PartialEq for State {
        fn eq(&self, other: &Self) -> bool {
            self.cost == other.cost && self.node == other.node
        }
    }
    impl Eq for State {}
    impl Ord for State {
        fn cmp(&self, other: &Self) -> Ordering {
            other
                .cost
                .total_cmp(&self.cost)
                .then_with(|| self.node.cmp(&other.node))
        }
    }
    impl PartialOrd for State {
        fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
            Some(self.cmp(other))
        }
    }

    let mut dist = vec![f64::INFINITY; n];
    let mut heap = BinaryHeap::new();
    dist[src] = 0.0;
    heap.push(State {
        cost: 0.0,
        node: src,
    });

    while let Some(State { cost, node }) = heap.pop() {
        if cost > dist[node] || cost > max_seconds {
            continue;
        }
        for &(nxt, w) in &adj[node] {
            let ni = nxt as usize;
            let nc = cost + w;
            if nc <= max_seconds && nc < dist[ni] {
                dist[ni] = nc;
                heap.push(State { cost: nc, node: ni });
            }
        }
    }

    let mut reached_coords = Vec::new();
    for i in 0..n {
        if dist[i] <= max_seconds {
            reached_coords.push((lats[i], lons[i]));
        }
    }
    Ok(Some((n, reached_coords)))
}
