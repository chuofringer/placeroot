//! Fast HTTP/2 Overture PMTiles v3 + MVT spatial query engine.
//!
//! Uses bundled 3-16 KiB PMTiles root directories to resolve any point or
//! radius query in 2 RTTs over HTTP/2 (leaf dir + tile) with local disk
//! caching of leaf directories and MVT tiles.

use crate::s3_fast::{client, get_range_hedged, runtime, sha256_hex16};
use flate2::read::GzDecoder;
use std::collections::HashMap;
use std::f64::consts::PI;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

const EARTH_RADIUS_M: f64 = 6_371_000.0;
const MAX_TILES_PER_QUERY: usize = 9;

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

    // Fetch all needed tiles concurrently (resolving leaf directories in parallel)
    let mut tasks = Vec::with_capacity(tiles.len());
    for (z, tx, ty) in tiles {
        let tid = zxy_to_tile_id(z, tx, ty);
        let first = find_in_dir(&root_entries, tid);
        let u = url.clone();
        let pdir = pm_cache.clone();
        tasks.push(tokio::spawn(async move {
            let mut cur = first;
            while let Some((true, loff, llen)) = cur {
                let leaf_path = pdir.join(format!("leaf_{loff}_{llen}.bin"));
                let raw = fetch_cached_range(&u, leaf_off + loff, llen, &leaf_path).await?;
                let dec = if internal_comp == 2 {
                    gunzip(&raw)?
                } else {
                    raw
                };
                let entries = decode_dir(&dec)?;
                cur = find_in_dir(&entries, tid);
            }
            if let Some((false, toff, tlen)) = cur {
                let tile_path = pdir.join(format!("t_{z}_{tx}_{ty}.mvt"));
                let raw = fetch_cached_range(&u, tile_off + toff, tlen, &tile_path).await?;
                let mvt = if tile_comp == 2 { gunzip(&raw)? } else { raw };
                Ok::<Option<(u8, u64, u64, Vec<u8>)>, String>(Some((z, tx, ty, mvt)))
            } else {
                Ok(None)
            }
        }));
    }

    let mut raw_out: Vec<DecodedFeature> = Vec::new();
    for t in tasks {
        if let Some((z, tx, ty, mvt)) = t.await.map_err(|e| format!("join: {e}"))?? {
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
