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
use std::sync::{Arc, Mutex, OnceLock};
use tokio::sync::Semaphore;

const EARTH_RADIUS_M: f64 = 6_371_000.0;
const MAX_TILES_PER_QUERY: usize = 25;
const MAX_TILES_FILTERED_QUERY: usize = 64;
const MAX_CONCURRENT_TILE_FETCHES: usize = 24;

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
        if let Ok(f) = fs::OpenOptions::new().write(true).open(cache_path) {
            let _ = f.set_modified(std::time::SystemTime::now());
        }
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
            if fs::rename(&tmp, cache_path).is_err() {
                let _ = fs::remove_file(&tmp);
            }
        } else {
            let _ = fs::remove_file(&tmp);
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

/// Lowercase + strip common Latin diacritics (mirrors Python `_fold_poi_name`
/// and DuckDB `lower(strip_accents(...))` so "Cafe" matches "Café" and
/// "Munchen" matches "München"). Fast-paths pure ASCII.
pub(crate) fn fold_accents(s: &str) -> String {
    if s.is_ascii() {
        return s.to_ascii_lowercase();
    }
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        if ch.is_ascii() {
            out.push(ch.to_ascii_lowercase());
            continue;
        }
        // Skip Unicode combining diacritical marks (NFD form).
        if matches!(
            ch,
            '\u{0300}'..='\u{036F}'
                | '\u{1AB0}'..='\u{1AFF}'
                | '\u{1DC0}'..='\u{1DFF}'
                | '\u{20D0}'..='\u{20FF}'
                | '\u{FE20}'..='\u{FE2F}'
        ) {
            continue;
        }
        let folded: Option<char> = match ch {
            'À' | 'Á' | 'Â' | 'Ã' | 'Ä' | 'Å' | 'à' | 'á' | 'â' | 'ã' | 'ä' | 'å' | 'Ā' | 'ā'
            | 'Ă' | 'ă' | 'Ą' | 'ą' | 'Ǎ' | 'ǎ' | 'Ǻ' | 'ǻ' | 'Ạ' | 'ạ' | 'Ả' | 'ả' | 'Ấ' | 'ấ'
            | 'Ầ' | 'ầ' | 'Ẩ' | 'ẩ' | 'Ẫ' | 'ẫ' | 'Ậ' | 'ậ' | 'Ắ' | 'ắ' | 'Ằ' | 'ằ' | 'Ẳ' | 'ẳ'
            | 'Ẵ' | 'ẵ' | 'Ặ' | 'ặ' => Some('a'),
            'Ç' | 'ç' | 'Ć' | 'ć' | 'Ĉ' | 'ĉ' | 'Ċ' | 'ċ' | 'Č' | 'č' => Some('c'),
            'Ď' | 'ď' | 'Đ' | 'đ' => Some('d'),
            'È' | 'É' | 'Ê' | 'Ë' | 'è' | 'é' | 'ê' | 'ë' | 'Ē' | 'ē' | 'Ĕ' | 'ĕ' | 'Ė' | 'ė'
            | 'Ę' | 'ę' | 'Ě' | 'ě' | 'Ẹ' | 'ẹ' | 'Ẻ' | 'ẻ' | 'Ẽ' | 'ẽ' | 'Ế' | 'ế' | 'Ề' | 'ề'
            | 'Ể' | 'ể' | 'Ễ' | 'ễ' | 'Ệ' | 'ệ' => Some('e'),
            'Ĝ' | 'ĝ' | 'Ğ' | 'ğ' | 'Ġ' | 'ġ' | 'Ģ' | 'ģ' => Some('g'),
            'Ĥ' | 'ĥ' | 'Ħ' | 'ħ' => Some('h'),
            'Ì' | 'Í' | 'Î' | 'Ï' | 'ì' | 'í' | 'î' | 'ï' | 'Ĩ' | 'ĩ' | 'Ī' | 'ī' | 'Ĭ' | 'ĭ'
            | 'Į' | 'į' | 'İ' | 'ı' | 'Ǐ' | 'ǐ' | 'Ỉ' | 'ỉ' | 'Ị' | 'ị' => Some('i'),
            'Ĵ' | 'ĵ' => Some('j'),
            'Ķ' | 'ķ' => Some('k'),
            'Ĺ' | 'ĺ' | 'Ļ' | 'ļ' | 'Ľ' | 'ľ' | 'Ŀ' | 'ŀ' | 'Ł' | 'ł' => Some('l'),
            'Ñ' | 'ñ' | 'Ń' | 'ń' | 'Ņ' | 'ņ' | 'Ň' | 'ň' => Some('n'),
            'Ò' | 'Ó' | 'Ô' | 'Õ' | 'Ö' | 'Ø' | 'ò' | 'ó' | 'ô' | 'õ' | 'ö' | 'ø' | 'Ō' | 'ō'
            | 'Ŏ' | 'ŏ' | 'Ő' | 'ő' | 'Ơ' | 'ơ' | 'Ǒ' | 'ǒ' | 'Ǿ' | 'ǿ' | 'Ọ' | 'ọ' | 'Ỏ' | 'ỏ'
            | 'Ố' | 'ố' | 'Ồ' | 'ồ' | 'Ổ' | 'ổ' | 'Ỗ' | 'ỗ' | 'Ộ' | 'ộ' | 'Ớ' | 'ớ' | 'Ờ' | 'ờ'
            | 'Ở' | 'ở' | 'Ỡ' | 'ỡ' | 'Ợ' | 'ợ' => Some('o'),
            'Ŕ' | 'ŕ' | 'Ŗ' | 'ŗ' | 'Ř' | 'ř' => Some('r'),
            'Ś' | 'ś' | 'Ŝ' | 'ŝ' | 'Ş' | 'ş' | 'Š' | 'š' | 'Ș' | 'ș' => Some('s'),
            'Ţ' | 'ţ' | 'Ť' | 'ť' | 'Ŧ' | 'ŧ' | 'Ț' | 'ț' => Some('t'),
            'Ù' | 'Ú' | 'Û' | 'Ü' | 'ù' | 'ú' | 'û' | 'ü' | 'Ũ' | 'ũ' | 'Ū' | 'ū' | 'Ŭ' | 'ŭ'
            | 'Ů' | 'ů' | 'Ű' | 'ű' | 'Ų' | 'ų' | 'Ư' | 'ư' | 'Ǔ' | 'ǔ' | 'Ụ' | 'ụ' | 'Ủ' | 'ủ'
            | 'Ứ' | 'ứ' | 'Ừ' | 'ừ' | 'Ử' | 'ử' | 'Ữ' | 'ữ' | 'Ự' | 'ự' => Some('u'),
            'Ŵ' | 'ŵ' => Some('w'),
            'Ý' | 'ý' | 'ÿ' | 'Ŷ' | 'ŷ' | 'Ÿ' | 'Ỳ' | 'ỳ' | 'Ỵ' | 'ỵ' | 'Ỷ' | 'ỷ' | 'Ỹ' | 'ỹ' => {
                Some('y')
            }
            'Ź' | 'ź' | 'Ż' | 'ż' | 'Ž' | 'ž' => Some('z'),
            _ => None,
        };
        if let Some(c) = folded {
            out.push(c);
        } else {
            for lc in ch.to_lowercase() {
                out.push(lc);
            }
        }
    }
    out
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
    name_filters: Option<&[String]>,
    cat_filters: Option<&[String]>,
    out: &mut Vec<DecodedFeature>,
) {
    let folded_name_filters: Option<Vec<String>> =
        name_filters.map(|nfs| nfs.iter().map(|nf| fold_accents(nf)).collect());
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

            let has_filters = name_filters.is_some() || cat_filters.is_some();
            let k_name = if has_filters { keys.iter().position(|k| k == "@name") } else { None };
            let k_names = if has_filters { keys.iter().position(|k| k == "names") } else { None };
            let k_basic_cat = if has_filters {
                keys.iter().position(|k| k == "basic_category")
            } else {
                None
            };
            let k_tax = if has_filters { keys.iter().position(|k| k == "taxonomy") } else { None };

            let mut tags: Vec<usize> = Vec::with_capacity(24);
            let mut geom_cmds: Vec<u32> = Vec::with_capacity(16);

            for feat in raw_features {
                tags.clear();
                geom_cmds.clear();
                let mut fp = 0;
                let mut gtype = 0u64;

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

                // Predicate pushdown BEFORE geometry decode & haversine (~15x faster on dense tiles).
                if has_filters {
                    let mut name_str: Option<&str> = None;
                    let mut names_json: Option<&str> = None;
                    let mut basic_cat: Option<&str> = None;
                    let mut tax_json: Option<&str> = None;
                    for pair in tags.chunks_exact(2) {
                        let ki = pair[0];
                        if Some(ki) == k_name {
                            if let Some(Some(PropVal::Str(v))) = vals.get(pair[1]) {
                                name_str = Some(v.as_str());
                            }
                        } else if Some(ki) == k_names {
                            if let Some(Some(PropVal::Str(v))) = vals.get(pair[1]) {
                                names_json = Some(v.as_str());
                            }
                        } else if Some(ki) == k_basic_cat {
                            if let Some(Some(PropVal::Str(v))) = vals.get(pair[1]) {
                                basic_cat = Some(v.as_str());
                            }
                        } else if Some(ki) == k_tax {
                            if let Some(Some(PropVal::Str(v))) = vals.get(pair[1]) {
                                tax_json = Some(v.as_str());
                            }
                        }
                    }
                    if let Some(nfs) = folded_name_filters.as_deref() {
                        let candidate = name_str.or(names_json).unwrap_or("");
                        if candidate.is_empty() {
                            continue;
                        }
                        let cand_low = fold_accents(candidate);
                        let matched = nfs.iter().any(|nf| {
                            if nf.contains('\t') {
                                nf.split('\t').all(|tok| cand_low.contains(tok))
                            } else {
                                cand_low.contains(nf.as_str())
                            }
                        });
                        if !matched {
                            continue;
                        }
                    }
                    if let Some(cfs) = cat_filters {
                        let bc_low = basic_cat.map(|s| s.to_lowercase());
                        let tx_low = tax_json.map(|s| s.to_lowercase());
                        let matched = cfs.iter().any(|cf| {
                            bc_low.as_deref().map_or(false, |b| b.contains(cf.as_str()))
                                || tx_low.as_deref().map_or(false, |t| t.contains(cf.as_str()))
                        });
                        if !matched {
                            continue;
                        }
                    }
                }

                let (feat_lat, feat_lon, dist_m, area_m2) = if !point_in_poly_only && gtype == 1 {
                    // Zero-allocation MVT Point decode: MoveTo(1) + dx + dy
                    if geom_cmds.len() < 3 || (geom_cmds[0] & 7) != 1 {
                        continue;
                    }
                    let px = zigzag(geom_cmds[1] as u64) as f64;
                    let py = zigzag(geom_cmds[2] as u64) as f64;
                    let (lon, lat) = tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                    let d = haversine_m(q_lat, q_lon, lat, lon);
                    if d > radius_m {
                        continue;
                    }
                    (lat, lon, d, 0.0)
                } else {
                    let paths = decode_mvt_geom(&geom_cmds);
                    if paths.is_empty() {
                        continue;
                    }
                    if point_in_poly_only {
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
                            2 => {
                                // LineString: closest vertex + bbox center
                                let (mut minx, mut maxx, mut miny, mut maxy) = (
                                    f64::INFINITY,
                                    f64::NEG_INFINITY,
                                    f64::INFINITY,
                                    f64::NEG_INFINITY,
                                );
                                let mut best_d = f64::INFINITY;
                                let mut best_pt = (q_lat, q_lon);
                                for line in &paths {
                                    for &(px, py) in line {
                                        minx = minx.min(px);
                                        maxx = maxx.max(px);
                                        miny = miny.min(py);
                                        maxy = maxy.max(py);
                                        let (lon, lat) =
                                            tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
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
                                let (mut minx, mut maxx, mut miny, mut maxy) = (
                                    f64::INFINITY,
                                    f64::NEG_INFINITY,
                                    f64::INFINITY,
                                    f64::NEG_INFINITY,
                                );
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

static LEAF_DIR_CACHE: OnceLock<Mutex<HashMap<(String, u64, u64), Arc<Vec<DirEntry>>>>> =
    OnceLock::new();

fn leaf_dir_cache() -> &'static Mutex<HashMap<(String, u64, u64), Arc<Vec<DirEntry>>>> {
    LEAF_DIR_CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

async fn resolve_tile_locs_async(
    url: &str,
    root_entries: &[DirEntry],
    leaf_off: u64,
    internal_comp: u8,
    tiles: &[(u8, u64, u64)],
    pm_cache: &Path,
    sem: &Arc<Semaphore>,
) -> Result<Vec<(u8, u64, u64, Option<(bool, u64, u64)>)>, String> {
    let mut tile_locs: Vec<(u8, u64, u64, Option<(bool, u64, u64)>)> = tiles
        .iter()
        .map(|&(z, tx, ty)| {
            let tid = zxy_to_tile_id(z, tx, ty);
            (z, tx, ty, find_in_dir(root_entries, tid))
        })
        .collect();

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
        let mut leaf_map: HashMap<(u64, u64), Arc<Vec<DirEntry>>> = HashMap::new();
        let mut to_fetch_leaves: Vec<(u64, u64)> = Vec::new();
        {
            let guard = leaf_dir_cache().lock().unwrap();
            for (loff, llen) in unique_leaves {
                if let Some(hit) = guard.get(&(url.to_string(), loff, llen)) {
                    leaf_map.insert((loff, llen), hit.clone());
                } else {
                    to_fetch_leaves.push((loff, llen));
                }
            }
        }
        if !to_fetch_leaves.is_empty() {
            let mut leaf_tasks = Vec::with_capacity(to_fetch_leaves.len());
            for (loff, llen) in to_fetch_leaves {
                let u = url.to_string();
                let leaf_path = pm_cache.join(format!("leaf_{loff}_{llen}.bin"));
                let s = sem.clone();
                leaf_tasks.push(tokio::spawn(async move {
                    let _permit = s.acquire().await.map_err(|e| e.to_string())?;
                    let raw = fetch_cached_range(&u, leaf_off + loff, llen, &leaf_path).await?;
                    let dec = if internal_comp == 2 {
                        match gunzip(&raw) {
                            Ok(d) => d,
                            Err(_) => {
                                let _ = fs::remove_file(&leaf_path);
                                let fresh =
                                    fetch_cached_range(&u, leaf_off + loff, llen, &leaf_path)
                                        .await?;
                                gunzip(&fresh)?
                            }
                        }
                    } else {
                        raw
                    };
                    let entries = Arc::new(decode_dir(&dec)?);
                    Ok::<((u64, u64), Arc<Vec<DirEntry>>), String>(((loff, llen), entries))
                }));
            }
            let mut newly_loaded: Vec<((u64, u64), Arc<Vec<DirEntry>>)> =
                Vec::with_capacity(leaf_tasks.len());
            for t in leaf_tasks {
                let item = t.await.map_err(|e| format!("join: {e}"))??;
                leaf_map.insert(item.0, item.1.clone());
                newly_loaded.push(item);
            }
            let mut guard = leaf_dir_cache().lock().unwrap();
            if guard.len() + newly_loaded.len() > 2048 {
                guard.clear();
            }
            for ((loff, llen), entries) in newly_loaded {
                guard.insert((url.to_string(), loff, llen), entries);
            }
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

    Ok(tile_locs)
}

async fn prefetch_leaves_async(
    url: &str,
    root_entries: &[DirEntry],
    leaf_off: u64,
    internal_comp: u8,
    tiles: &[(u8, u64, u64)],
    pm_cache: &Path,
) -> Result<(), String> {
    let sem = Arc::new(Semaphore::new(MAX_CONCURRENT_TILE_FETCHES));
    let _ = resolve_tile_locs_async(url, root_entries, leaf_off, internal_comp, tiles, pm_cache, &sem).await?;
    Ok(())
}

async fn fetch_tiles_raw_async(
    url: &str,
    root_entries: &[DirEntry],
    leaf_off: u64,
    tile_off: u64,
    internal_comp: u8,
    tiles: &[(u8, u64, u64)],
    pm_cache: &Path,
) -> Result<Vec<(u8, u64, u64, Vec<u8>)>, String> {
    let sem = Arc::new(Semaphore::new(MAX_CONCURRENT_TILE_FETCHES));
    // Pass 1: resolve all unique leaf directories in parallel (hits LEAF_DIR_CACHE
    // in 0ms for Wave 1+ after Wave 0 prefetches the query circle's leaves).
    let tile_locs = resolve_tile_locs_async(
        url,
        root_entries,
        leaf_off,
        internal_comp,
        tiles,
        pm_cache,
        &sem,
    )
    .await?;

    // Pass 2: serve cached tiles from disk, and coalesce Hilbert-contiguous
    // uncached tiles (gap <= 48 KiB, max chunk <= 768 KiB) into ~8-12x fewer
    // HTTP Range GETs across the 6-connection hedged pool.
    let mut out: Vec<(u8, u64, u64, Vec<u8>)> = Vec::with_capacity(tile_locs.len());
    // (abs_offset, length, z, tx, ty, cache_path)
    let mut missing: Vec<(u64, u64, u8, u64, u64, PathBuf)> = Vec::new();
    for (z, tx, ty, loc) in tile_locs {
        if let Some((false, toff, tlen)) = loc {
            let tile_path = pm_cache.join(format!("t_{z}_{tx}_{ty}.mvt"));
            if let Ok(raw) = fs::read(&tile_path) {
                if raw.len() == tlen as usize && !raw.is_empty() {
                    out.push((z, tx, ty, raw));
                    continue;
                }
                let _ = fs::remove_file(&tile_path);
            }
            missing.push((tile_off + toff, tlen, z, tx, ty, tile_path));
        }
    }

    if !missing.is_empty() {
        missing.sort_by_key(|m| m.0);
        const TILE_GAP_BYTES: u64 = 48 * 1024;
        const MAX_CHUNK_BYTES: u64 = 768 * 1024;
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

        let mut chunk_tasks = Vec::with_capacity(chunks.len());
        for (cstart, cend, items) in chunks {
            let u = url.to_string();
            let s = sem.clone();
            chunk_tasks.push(tokio::spawn(async move {
                let _permit = s.acquire().await.map_err(|e| e.to_string())?;
                let range_hdr = format!("bytes={cstart}-{}", cend - 1);
                let (buf, _) = get_range_hedged(client(), &u, &range_hdr).await?;
                let mut raw_tiles = Vec::with_capacity(items.len());
                let mut to_write: Vec<(PathBuf, Vec<u8>)> = Vec::with_capacity(items.len());
                for (off, len, z, tx, ty, tile_path) in items {
                    let rel = (off - cstart) as usize;
                    let slice = buf
                        .get(rel..rel + len as usize)
                        .ok_or_else(|| "coalesced PMTiles slice out of bounds".to_string())?;
                    let v = slice.to_vec();
                    to_write.push((tile_path, v.clone()));
                    raw_tiles.push((z, tx, ty, v));
                }
                Ok::<(Vec<(u8, u64, u64, Vec<u8>)>, Vec<(PathBuf, Vec<u8>)>), String>((
                    raw_tiles, to_write,
                ))
            }));
        }

        let mut all_writes: Vec<(PathBuf, Vec<u8>)> = Vec::new();
        for t in chunk_tasks {
            let (raw_tiles, writes) = t.await.map_err(|e| format!("join: {e}"))??;
            out.extend(raw_tiles);
            all_writes.extend(writes);
        }
        if !all_writes.is_empty() {
            let cache_dir_owned = pm_cache.to_path_buf();
            std::thread::spawn(move || {
                let _ = fs::create_dir_all(&cache_dir_owned);
                for (tile_path, data) in all_writes {
                    let seq = PM_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
                    let tmp = tile_path.with_extension(format!("tmp.{seq}"));
                    if fs::write(&tmp, &data).is_ok() {
                        let _ = fs::rename(&tmp, &tile_path);
                    }
                }
            });
        }
    }
    Ok(out)
}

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
    let raw_tiles = fetch_tiles_raw_async(
        url,
        root_entries,
        leaf_off,
        tile_off,
        internal_comp,
        tiles,
        pm_cache,
    )
    .await?;
    if tile_comp != 2 {
        return Ok(raw_tiles);
    }
    if raw_tiles.len() >= 8 {
        let n_threads = std::thread::available_parallelism()
            .map(|n| n.get().min(8))
            .unwrap_or(4);
        let chunk_sz = (raw_tiles.len() + n_threads - 1) / n_threads;
        std::thread::scope(|s| {
            let mut handles = Vec::new();
            for chunk in raw_tiles.chunks(chunk_sz) {
                handles.push(s.spawn(move || {
                    chunk
                        .iter()
                        .map(|(z, tx, ty, raw)| Ok((*z, *tx, *ty, gunzip(raw)?)))
                        .collect::<Result<Vec<_>, String>>()
                }));
            }
            let mut out = Vec::with_capacity(raw_tiles.len());
            for h in handles {
                out.extend(h.join().unwrap()?);
            }
            Ok(out)
        })
    } else {
        raw_tiles
            .into_iter()
            .map(|(z, tx, ty, raw)| Ok((z, tx, ty, gunzip(&raw)?)))
            .collect()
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
    name_filters: Option<Vec<String>>,
    cat_filters: Option<Vec<String>>,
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

    let has_filter = name_filters.is_some() || cat_filters.is_some();
    let max_tiles = if has_filter {
        MAX_TILES_FILTERED_QUERY
    } else {
        MAX_TILES_PER_QUERY
    };

    // Determine all (z, x, y) tiles intersecting the query circle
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
        let mut t = Vec::new();
        for x in x0..=x1 {
            for y in y0..=y1 {
                let (lon_w, lat_n) = tile_pixel_to_lonlat(max_z, x, y, 0.0, 0.0, 1.0);
                let (lon_e, lat_s) = tile_pixel_to_lonlat(max_z, x, y, 1.0, 1.0, 1.0);
                let clat = lat.clamp(lat_s, lat_n);
                let clon = lon.clamp(lon_w, lon_e);
                if haversine_m(lat, lon, clat, clon) <= radius_m {
                    t.push((max_z, x, y));
                }
            }
        }
        if t.len() > max_tiles {
            return Ok(None);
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

    let nf_ref = name_filters.as_deref();
    let cf_ref = cat_filters.as_deref();
    let mut raw_out: Vec<DecodedFeature> = Vec::new();
    if fetched_tiles.len() >= 6 {
        let n_threads = std::thread::available_parallelism()
            .map(|n| n.get().min(8))
            .unwrap_or(4);
        let chunk_sz = (fetched_tiles.len() + n_threads - 1) / n_threads;
        let parts: Vec<Vec<DecodedFeature>> = std::thread::scope(|s| {
            let mut handles = Vec::new();
            for chunk in fetched_tiles.chunks(chunk_sz) {
                let layers_ref = &layers;
                handles.push(s.spawn(move || {
                    let mut local = Vec::new();
                    for (z, tx, ty, mvt) in chunk {
                        decode_mvt_tile(
                            mvt,
                            *z,
                            *tx,
                            *ty,
                            layers_ref,
                            lat,
                            lon,
                            radius_m,
                            point_in_poly_only,
                            nf_ref,
                            cf_ref,
                            &mut local,
                        );
                    }
                    local
                }));
            }
            handles.into_iter().map(|h| h.join().unwrap()).collect()
        });
        for p in parts {
            raw_out.extend(p);
        }
    } else {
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
                nf_ref,
                cf_ref,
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
    name_filters: Option<Vec<String>>,
    cat_filters: Option<Vec<String>>,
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
        name_filters,
        cat_filters,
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
    bool,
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
        if let Some(b) = entry.get("between") {
            if !b.is_null() {
                let Some(pair) = b.as_array() else {
                    continue;
                };
                if pair.len() != 2 {
                    continue;
                }
                let (Some(s), Some(e)) = (pair[0].as_f64(), pair[1].as_f64()) else {
                    continue;
                };
                if !(s <= 0.0 && e >= 1.0) {
                    continue;
                }
            }
        }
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
    if !raw.contains("\"denied\"") {
        return (true, true);
    }
    if raw == "[{\"access_type\":\"denied\",\"when\":{\"heading\":\"backward\"}}]" {
        return (true, false);
    }
    if raw == "[{\"access_type\":\"denied\",\"when\":{\"heading\":\"forward\"}}]" {
        return (false, true);
    }
    if raw == "[{\"access_type\":\"denied\"}]" {
        return (false, false);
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
        let Some(b) = entry.get("between") else {
            return true;
        };
        if b.is_null() {
            return true;
        }
        let Some(pair) = b.as_array() else {
            return false;
        };
        if pair.len() != 2 {
            return false;
        }
        let (Some(s), Some(e)) = (pair[0].as_f64(), pair[1].as_f64()) else {
            return false;
        };
        s <= 0.0 && e >= 1.0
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
    max_segments: usize,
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

    let truncated = segments.len() > max_segments;
    if truncated {
        segments.truncate(max_segments);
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
        node_ids,
        lats,
        lons,
        edge_a,
        edge_b,
        weights,
        lengths,
        directed,
        edge_names,
        truncated,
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
    max_segments: usize,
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
        max_segments,
    ))
}

#[inline]
fn fnv1a_u64(s: &str) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325;
    for &b in s.as_bytes() {
        h ^= b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    h
}

/// Fast, zero-serde_json parser for Overture `speed_limits` JSON string.
/// Handles any key order inside `{"max_speed":{"unit":"mph","value":25}}`.
/// Delegates to `parse_speed_limit_m_s` when `between` sub-segment ranges are present.
fn parse_speed_limit_fast(raw: &str) -> Option<f64> {
    if raw.contains("\"between\"") {
        return parse_speed_limit_m_s(raw);
    }
    let mut best: Option<f64> = None;
    let mut rest = raw;
    while let Some(idx) = rest.find("\"max_speed\":") {
        let after = &rest[idx + 12..];
        let Some(open) = after.find('{') else {
            break;
        };
        let inside = &after[open + 1..];
        let Some(close) = inside.find('}') else {
            break;
        };
        let obj = &inside[..close];
        if let Some(vi) = obj.find("\"value\":") {
            let vs = obj[vi + 8..].trim_start();
            let end_num = vs
                .find(|c: char| !matches!(c, '0'..='9' | '.' | '-'))
                .unwrap_or(vs.len());
            if let Ok(v) = vs[..end_num].parse::<f64>() {
                let m_s = if obj.contains("\"mph\"") {
                    v * 0.44704
                } else if obj.contains("\"m/s\"") {
                    v
                } else {
                    v / 3.6
                };
                if m_s > 0.0 && best.map_or(true, |b| m_s < b) {
                    best = Some(m_s);
                }
            }
        }
        rest = &inside[close + 1..];
    }
    best
}

#[derive(Default)]
struct IdentityHasher(u64);

impl std::hash::Hasher for IdentityHasher {
    #[inline]
    fn finish(&self) -> u64 {
        self.0
    }
    #[inline]
    fn write(&mut self, _bytes: &[u8]) {}
    #[inline]
    fn write_u64(&mut self, i: u64) {
        self.0 = i;
    }
}

type FastU64BuildHasher = std::hash::BuildHasherDefault<IdentityHasher>;
type FastU64Map<V> = HashMap<u64, V, FastU64BuildHasher>;
type FastU64Set = HashSet<u64, FastU64BuildHasher>;

struct FastSeg {
    seg_key: u64,
    cid_start: u32,
    cid_len: u16,
    speed_m_s: f64,
    fwd: bool,
    bwd: bool,
}

struct CachedTransportTile {
    connectors: Vec<(u64, f64, f64)>,
    seg_cids: Vec<u64>,
    segments: Vec<FastSeg>,
    has_highway: bool,
    max_speed_m_s: f64,
    raw_mvt: Vec<u8>,
    tile_comp: u8,
}

static TRANSPORT_TILE_CACHE: OnceLock<Mutex<HashMap<(String, u8, u64, u64), Arc<CachedTransportTile>>>> =
    OnceLock::new();

fn transport_tile_cache() -> &'static Mutex<HashMap<(String, u8, u64, u64), Arc<CachedTransportTile>>> {
    TRANSPORT_TILE_CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Zero-copy `&str` MVT decoder for transportation tiles (zero String allocations
/// for MVT keys/values/connector IDs, zero per-point or per-segment heap allocations).
fn decode_transport_tile_fast(
    mvt: &[u8],
    z: u8,
    tx: u64,
    ty: u64,
    excluded: &HashSet<String>,
    mode: &str,
    respects_oneway: bool,
    bake_time: bool,
) -> CachedTransportTile {
    let mut connectors: Vec<(u64, f64, f64)> = Vec::new();
    let mut seg_cids: Vec<u64> = Vec::new();
    let mut segments: Vec<FastSeg> = Vec::new();
    let mut has_highway = false;
    let mut max_speed_m_s: f64 = 0.0;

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
            let mut layer_name: &str = "";
            let mut extent: f64 = 4096.0;
            let mut keys: Vec<&str> = Vec::new();
            let mut vals: Vec<Option<&str>> = Vec::new();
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
                        layer_name = std::str::from_utf8(&layer_bytes[lp..e]).unwrap_or("");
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
                        keys.push(std::str::from_utf8(&layer_bytes[lp..e]).unwrap_or(""));
                        lp = e;
                    }
                    (4, 2) => {
                        let Some(n) = read_varint(layer_bytes, &mut lp) else {
                            break;
                        };
                        let e = (lp + n as usize).min(layer_bytes.len());
                        let vb = &layer_bytes[lp..e];
                        let mut vp = 0;
                        let mut sval: Option<&str> = None;
                        while vp < vb.len() {
                            let Some(vt) = read_varint(vb, &mut vp) else {
                                break;
                            };
                            if (vt >> 3) == 1 && (vt & 7) == 2 {
                                if let Some(sn) = read_varint(vb, &mut vp) {
                                    let se = (vp + sn as usize).min(vb.len());
                                    sval = std::str::from_utf8(&vb[vp..se]).ok();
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

            let is_conn = layer_name == "connector";
            let is_seg = layer_name == "segment";
            if !is_conn && !is_seg {
                continue;
            }
            if is_conn {
                connectors.reserve(raw_features.len());
            } else {
                segments.reserve(raw_features.len());
                seg_cids.reserve(raw_features.len() * 3);
            }

            // Pre-resolve the integer key indices once per layer (O(1) tag matching!)
            let k_id = keys.iter().position(|&k| k == "id");
            let k_subtype = keys.iter().position(|&k| k == "subtype");
            let k_class = keys.iter().position(|&k| k == "class");
            let k_conns = keys.iter().position(|&k| k == "connectors");
            let k_access = keys.iter().position(|&k| k == "access_restrictions");
            let k_speed = keys.iter().position(|&k| k == "speed_limits");

            let mut tags: Vec<usize> = Vec::with_capacity(24);
            let mut geom_cmds: Vec<u32> = Vec::with_capacity(8);

            for feat in raw_features {
                tags.clear();
                geom_cmds.clear();
                let mut fp = 0;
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
                        (4, 2) if is_conn => {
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
                    let Some(ki) = k_id else { continue };
                    for pair in tags.chunks_exact(2) {
                        if pair[0] == ki {
                            if let Some(Some(cid)) = vals.get(pair[1]) {
                                // Zero-allocation MVT Point decode: MoveTo(1) + dx + dy
                                if geom_cmds.len() >= 3 && (geom_cmds[0] & 7) == 1 {
                                    let px = zigzag(geom_cmds[1] as u64) as f64;
                                    let py = zigzag(geom_cmds[2] as u64) as f64;
                                    let (lon, lat) =
                                        tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                                    connectors.push((fnv1a_u64(cid), lat, lon));
                                }
                            }
                            break;
                        }
                    }
                } else {
                    let mut seg_id: Option<&str> = None;
                    let mut subtype: Option<&str> = None;
                    let mut cls: Option<&str> = None;
                    let mut conns_json: Option<&str> = None;
                    let mut access_json: Option<&str> = None;
                    let mut speed_json: Option<&str> = None;
                    for pair in tags.chunks_exact(2) {
                        let ki = pair[0];
                        let Some(Some(v)) = vals.get(pair[1]) else {
                            continue;
                        };
                        if Some(ki) == k_id {
                            seg_id = Some(v);
                        } else if Some(ki) == k_subtype {
                            subtype = Some(v);
                        } else if Some(ki) == k_class {
                            cls = Some(v);
                        } else if Some(ki) == k_conns {
                            conns_json = Some(v);
                        } else if Some(ki) == k_access {
                            access_json = Some(v);
                        } else if Some(ki) == k_speed {
                            speed_json = Some(v);
                        }
                    }
                    if subtype != Some("road") {
                        continue;
                    }
                    if let Some(c) = cls {
                        if excluded.contains(c) {
                            continue;
                        }
                        if matches!(c, "motorway" | "motorway_link" | "trunk" | "trunk_link") {
                            has_highway = true;
                        }
                    }
                    let Some(sid) = seg_id else { continue };
                    let Some(cj) = conns_json else { continue };
                    let (fwd, bwd) = if respects_oneway {
                        access_json.map_or((true, true), |aj| parse_oneway_allowed(aj, mode))
                    } else {
                        (true, true)
                    };
                    if !fwd && !bwd {
                        continue;
                    }
                    let speed_m_s = if bake_time {
                        speed_json
                            .and_then(parse_speed_limit_fast)
                            .unwrap_or_else(|| drive_class_speed_m_s(cls))
                    } else {
                        1.0
                    };
                    let cid_start = seg_cids.len();
                    let needle = "\"connector_id\":\"";
                    let mut rest = cj;
                    while let Some(idx) = rest.find(needle) {
                        let after = &rest[idx + needle.len()..];
                        if let Some(end_q) = after.find('"') {
                            seg_cids.push(fnv1a_u64(&after[..end_q]));
                            rest = &after[end_q + 1..];
                        } else {
                            break;
                        }
                    }
                    let cid_len = seg_cids.len() - cid_start;
                    if cid_len < 2 {
                        seg_cids.truncate(cid_start);
                        continue;
                    }
                    if speed_m_s > max_speed_m_s {
                        max_speed_m_s = speed_m_s;
                    }
                    segments.push(FastSeg {
                        seg_key: fnv1a_u64(sid),
                        cid_start: cid_start as u32,
                        cid_len: cid_len as u16,
                        speed_m_s,
                        fwd,
                        bwd,
                    });
                }
            }
        } else if skip_pb_field(mvt, &mut pos, wt).is_none() {
            break;
        }
    }

    CachedTransportTile {
        connectors,
        seg_cids,
        segments,
        has_highway,
        max_speed_m_s,
        raw_mvt: Vec::new(),
        tile_comp: 0,
    }
}

#[allow(clippy::too_many_arguments)]
async fn fetch_cached_transport_tiles_async(
    url: &str,
    cache_key: &str,
    root_entries: &[DirEntry],
    leaf_off: u64,
    tile_off: u64,
    internal_comp: u8,
    tile_comp: u8,
    tiles: &[(u8, u64, u64)],
    pm_cache: &Path,
    excluded: &HashSet<String>,
    mode: &str,
    respects_oneway: bool,
    bake_time: bool,
) -> Result<Vec<((u64, u64), Arc<CachedTransportTile>)>, String> {
    let mut out: Vec<((u64, u64), Arc<CachedTransportTile>)> = Vec::with_capacity(tiles.len());
    let mut to_fetch: Vec<(u8, u64, u64)> = Vec::new();
    {
        let guard = transport_tile_cache().lock().unwrap();
        for &(z, tx, ty) in tiles {
            if let Some(hit) = guard.get(&(cache_key.to_string(), z, tx, ty)) {
                out.push(((tx, ty), hit.clone()));
            } else {
                to_fetch.push((z, tx, ty));
            }
        }
    }
    if to_fetch.is_empty() {
        return Ok(out);
    }

    let fetched = fetch_tiles_raw_async(
        url,
        root_entries,
        leaf_off,
        tile_off,
        internal_comp,
        &to_fetch,
        pm_cache,
    )
    .await?;

    let decode_one = |z: u8, tx: u64, ty: u64, raw: &[u8]| -> Result<((u8, u64, u64), Arc<CachedTransportTile>), String> {
        let mvt_owned;
        let mvt: &[u8] = if tile_comp == 2 {
            mvt_owned = gunzip(raw)?;
            &mvt_owned
        } else {
            raw
        };
        let mut tile = decode_transport_tile_fast(
            mvt,
            z,
            tx,
            ty,
            excluded,
            mode,
            respects_oneway,
            bake_time,
        );
        tile.raw_mvt = raw.to_vec();
        tile.tile_comp = tile_comp;
        Ok(((z, tx, ty), Arc::new(tile)))
    };

    let decoded: Vec<((u8, u64, u64), Arc<CachedTransportTile>)> = if fetched.len() >= 6 {
        let n_threads = std::thread::available_parallelism()
            .map(|n| n.get().min(8))
            .unwrap_or(4);
        let chunk_sz = (fetched.len() + n_threads - 1) / n_threads;
        std::thread::scope(|s| {
            let mut handles = Vec::new();
            for chunk in fetched.chunks(chunk_sz) {
                let d_ref = &decode_one;
                handles.push(s.spawn(move || {
                    chunk
                        .iter()
                        .map(|(z, tx, ty, raw)| d_ref(*z, *tx, *ty, raw))
                        .collect::<Result<Vec<_>, String>>()
                }));
            }
            let mut merged = Vec::with_capacity(fetched.len());
            for h in handles {
                merged.extend(h.join().unwrap()?);
            }
            Ok::<Vec<_>, String>(merged)
        })?
    } else {
        fetched
            .iter()
            .map(|(z, tx, ty, raw)| decode_one(*z, *tx, *ty, raw))
            .collect::<Result<Vec<_>, String>>()?
    };

    {
        let mut guard = transport_tile_cache().lock().unwrap();
        if guard.len() + decoded.len() > 2000 {
            guard.clear();
        }
        for ((z, tx, ty), tile) in &decoded {
            guard.insert((cache_key.to_string(), *z, *tx, *ty), tile.clone());
        }
    }
    for ((_, tx, ty), tile) in decoded {
        out.push(((tx, ty), tile));
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
async fn isochrone_pmtiles_async(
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
    cache_dir: PathBuf,
    max_tiles: usize,
) -> Result<Option<(usize, usize, f64, Vec<(f64, f64)>, bool)>, String> {
    if max_tiles == 0 {
        return Ok(None);
    }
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

    let dlat_all = radius_m / 111_320.0;
    let dlon = radius_m / (111_320.0 * lat.to_radians().cos().abs().max(1e-6));
    if lon - dlon < -180.0 || lon + dlon > 180.0 {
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
    let mut excl_sorted = excluded_classes.clone();
    excl_sorted.sort();
    let cache_key = format!(
        "{url_hash}_{mode}_{respects_oneway}_{bake_time}_{}",
        excl_sorted.join(",")
    );
    let pm_cache = cache_dir.join("pmtiles").join(&url_hash);
    let excluded: HashSet<String> = excluded_classes.into_iter().collect();

    // Prefetch all leaf directories for the full radius_m circle in 1 parallel burst
    // (typically 2-6 tiny ~20 KiB leaves) so Wave 1+ have ZERO leaf-directory RTTs.
    let (ax0f, ay1f) = lonlat_to_tile_f(lon - dlon, lat - dlat_all, max_z);
    let (ax1f, ay0f) = lonlat_to_tile_f(lon + dlon, lat + dlat_all, max_z);
    let (ax0, ax1) = (ax0f.floor() as u64, ax1f.floor() as u64);
    let (ay0, ay1) = (ay0f.floor() as u64, ay1f.floor() as u64);
    let mut all_circle_tiles: Vec<(u8, u64, u64)> = Vec::new();
    let init_r = radius_m.min(7_500.0);
    let mut loaded_tiles: HashSet<(u64, u64)> = HashSet::new();
    let mut highway_tiles: HashSet<(u64, u64)> = HashSet::new();
    let mut tile_max_speed: HashMap<(u64, u64), f64> = HashMap::new();
    let mut wave_candidates: Vec<(f64, u64, u64)> = Vec::new();
    for x in ax0..=ax1 {
        for y in ay0..=ay1 {
            let (lon_w, lat_n) = tile_pixel_to_lonlat(max_z, x, y, 0.0, 0.0, 1.0);
            let (lon_e, lat_s) = tile_pixel_to_lonlat(max_z, x, y, 1.0, 1.0, 1.0);
            let clat = lat.clamp(lat_s, lat_n);
            let clon = lon.clamp(lon_w, lon_e);
            let d = haversine_m(lat, lon, clat, clon);
            if d <= radius_m {
                all_circle_tiles.push((max_z, x, y));
                if d <= init_r {
                    wave_candidates.push((d, x, y));
                }
            }
        }
    }
    let mut truncated = false;
    if wave_candidates.len() > max_tiles {
        wave_candidates.sort_by(|a, b| a.0.total_cmp(&b.0));
        wave_candidates.truncate(max_tiles);
        truncated = true;
    }
    let mut wave_tiles: Vec<(u8, u64, u64)> = Vec::with_capacity(wave_candidates.len().max(1));
    for (_, x, y) in wave_candidates {
        loaded_tiles.insert((x, y));
        wave_tiles.push((max_z, x, y));
    }
    if wave_tiles.is_empty() {
        let (xf, yf) = lonlat_to_tile_f(lon, lat, max_z);
        let (tx, ty) = (xf.floor() as u64, yf.floor() as u64);
        loaded_tiles.insert((tx, ty));
        wave_tiles.push((max_z, tx, ty));
        all_circle_tiles.push((max_z, tx, ty));
    }
    if all_circle_tiles.len() <= max_tiles {
        let _ = prefetch_leaves_async(
            &url,
            &root_entries,
            leaf_off,
            internal_comp,
            &all_circle_tiles,
            &pm_cache,
        )
        .await;
    }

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

    let mut connectors: FastU64Map<(f64, f64)> =
        HashMap::with_capacity_and_hasher(131_072, FastU64BuildHasher::default());
    let mut seen_segs: FastU64Set =
        HashSet::with_capacity_and_hasher(131_072, FastU64BuildHasher::default());
    let mut pending_pairs: Vec<(u64, u64, f64, bool, bool)> = Vec::new();
    let mut node_index: FastU64Map<usize> =
        HashMap::with_capacity_and_hasher(131_072, FastU64BuildHasher::default());
    let mut lats: Vec<f64> = Vec::with_capacity(131_072);
    let mut lons: Vec<f64> = Vec::with_capacity(131_072);
    let mut node_tile: Vec<(u64, u64)> = Vec::with_capacity(131_072);
    let mut adj: Vec<Vec<(u32, f64)>> = Vec::with_capacity(131_072);
    let mut undir: Vec<Vec<u32>> = Vec::with_capacity(65_536);
    let mut dist: Vec<f64> = Vec::with_capacity(131_072);
    let mut heap: BinaryHeap<State> = BinaryHeap::new();
    let mut snapped = false;

    let max_tile_idx = (1u64 << max_z) - 1;
    let tile_size_m =
        (40_075_016.686 * lat.to_radians().cos().abs().max(0.1)) / (1u64 << max_z) as f64;

    const MAX_ISO_WAVES: usize = 6;
    for wave in 0..MAX_ISO_WAVES {
        let tiles_data = fetch_cached_transport_tiles_async(
            &url,
            &cache_key,
            &root_entries,
            leaf_off,
            tile_off,
            internal_comp,
            tile_comp,
            &wave_tiles,
            &pm_cache,
            &excluded,
            &mode,
            respects_oneway,
            bake_time,
        )
        .await?;

        for ((tx, ty), td) in &tiles_data {
            if td.has_highway {
                highway_tiles.insert((*tx, *ty));
            }
            tile_max_speed
                .entry((*tx, *ty))
                .and_modify(|s| *s = s.max(td.max_speed_m_s))
                .or_insert(td.max_speed_m_s);
            for &(cid, la, lo) in &td.connectors {
                connectors.entry(cid).or_insert((la, lo));
            }
        }

        let need_undir = !snapped;
        let get_or_add_node = |cid: u64,
                               la: f64,
                               lo: f64,
                               node_index: &mut FastU64Map<usize>,
                               lats: &mut Vec<f64>,
                               lons: &mut Vec<f64>,
                               node_tile: &mut Vec<(u64, u64)>,
                               adj: &mut Vec<Vec<(u32, f64)>>,
                               undir: &mut Vec<Vec<u32>>,
                               dist: &mut Vec<f64>|
         -> usize {
            if let Some(&idx) = node_index.get(&cid) {
                return idx;
            }
            let idx = lats.len();
            node_index.insert(cid, idx);
            lats.push(la);
            lons.push(lo);
            let (xf, yf) = lonlat_to_tile_f(lo, la, max_z);
            node_tile.push((xf.floor() as u64, yf.floor() as u64));
            adj.push(Vec::new());
            if need_undir {
                undir.push(Vec::new());
            }
            dist.push(f64::INFINITY);
            idx
        };

        let add_pair = |ca: u64,
                        cb: u64,
                        speed: f64,
                        fwd: bool,
                        bwd: bool,
                        connectors: &FastU64Map<(f64, f64)>,
                        node_index: &mut FastU64Map<usize>,
                        lats: &mut Vec<f64>,
                        lons: &mut Vec<f64>,
                        node_tile: &mut Vec<(u64, u64)>,
                        adj: &mut Vec<Vec<(u32, f64)>>,
                        undir: &mut Vec<Vec<u32>>,
                        dist: &mut Vec<f64>,
                        heap: &mut BinaryHeap<State>|
         -> bool {
            let (Some(&(la_a, lo_a)), Some(&(la_b, lo_b))) = (connectors.get(&ca), connectors.get(&cb))
            else {
                return false;
            };
            let na = get_or_add_node(ca, la_a, lo_a, node_index, lats, lons, node_tile, adj, undir, dist);
            let nb = get_or_add_node(cb, la_b, lo_b, node_index, lats, lons, node_tile, adj, undir, dist);
            if na == nb {
                return true;
            }
            let w = (haversine_m(la_a, lo_a, la_b, lo_b) / speed) / dijkstra_speed;
            if need_undir {
                undir[na].push(nb as u32);
                undir[nb].push(na as u32);
            }
            if fwd {
                adj[na].push((nb as u32, w));
                if dist[na] < max_seconds && dist[na] + w < dist[nb] {
                    dist[nb] = dist[na] + w;
                    heap.push(State { cost: dist[nb], node: nb });
                }
            }
            if bwd {
                adj[nb].push((na as u32, w));
                if dist[nb] < max_seconds && dist[nb] + w < dist[na] {
                    dist[na] = dist[nb] + w;
                    heap.push(State { cost: dist[na], node: na });
                }
            }
            true
        };

        if !pending_pairs.is_empty() {
            let mut still_pending = Vec::new();
            for (ca, cb, spd, fwd, bwd) in pending_pairs.drain(..) {
                if !add_pair(
                    ca,
                    cb,
                    spd,
                    fwd,
                    bwd,
                    &connectors,
                    &mut node_index,
                    &mut lats,
                    &mut lons,
                    &mut node_tile,
                    &mut adj,
                    &mut undir,
                    &mut dist,
                    &mut heap,
                ) {
                    still_pending.push((ca, cb, spd, fwd, bwd));
                }
            }
            pending_pairs = still_pending;
        }

        for (_, td) in &tiles_data {
            for seg in &td.segments {
                if !seen_segs.insert(seg.seg_key) {
                    continue;
                }
                let s = seg.cid_start as usize;
                let e = s + seg.cid_len as usize;
                for w in td.seg_cids[s..e].windows(2) {
                    if !add_pair(
                        w[0],
                        w[1],
                        seg.speed_m_s,
                        seg.fwd,
                        seg.bwd,
                        &connectors,
                        &mut node_index,
                        &mut lats,
                        &mut lons,
                        &mut node_tile,
                        &mut adj,
                        &mut undir,
                        &mut dist,
                        &mut heap,
                    ) {
                        pending_pairs.push((w[0], w[1], seg.speed_m_s, seg.fwd, seg.bwd));
                    }
                }
            }
        }

        if !snapped {
            let n = lats.len();
            if n == 0 {
                return Ok(Some((0, 0, 0.0, Vec::new(), truncated)));
            }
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
            dist[src] = 0.0;
            heap.push(State { cost: 0.0, node: src });
            snapped = true;
            // Free undirected adjacency after Wave 0 snap (never needed again).
            undir = Vec::new();
        }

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

        // Precompute the set of loaded boundary tiles once per wave (~100 tiles)
        // instead of testing 8 neighbors for every reached node (~100k nodes).
        let mut boundary_tiles: HashSet<(u64, u64)> = HashSet::new();
        for &(ltx, lty) in &loaded_tiles {
            let is_b = (-1i64..=1).any(|dx| {
                (-1i64..=1).any(|dy| {
                    if dx == 0 && dy == 0 {
                        return false;
                    }
                    let nx = (ltx as i64 + dx).clamp(0, max_tile_idx as i64) as u64;
                    let ny = (lty as i64 + dy).clamp(0, max_tile_idx as i64) as u64;
                    !loaded_tiles.contains(&(nx, ny))
                })
            });
            if is_b {
                boundary_tiles.insert((ltx, lty));
            }
        }

        let mut best_in_boundary_tile: HashMap<(u64, u64), (f64, f64, f64)> = HashMap::new();
        for u in 0..lats.len() {
            let du = dist[u];
            if du >= max_seconds {
                continue;
            }
            let ut = node_tile[u];
            if !boundary_tiles.contains(&ut) {
                continue;
            }
            best_in_boundary_tile
                .entry(ut)
                .and_modify(|e| {
                    if du < e.0 {
                        *e = (du, lats[u], lons[u]);
                    }
                })
                .or_insert((du, lats[u], lons[u]));
        }

        let mut next_tiles_set: HashSet<(u64, u64)> = HashSet::new();
        for ((btx, bty), (min_du, bla, blo)) in best_in_boundary_tile {
            let tile_speed = if !bake_time {
                dijkstra_speed
            } else {
                let obs = tile_max_speed.get(&(btx, bty)).copied().unwrap_or(0.0);
                if highway_tiles.contains(&(btx, bty)) || obs >= 25.0 {
                    obs.max(40.0)
                } else {
                    obs.max(15.5)
                }
            };
            let rem_m = (max_seconds - min_du) * tile_speed + 250.0;
            let step = ((rem_m / tile_size_m).ceil() as i64).clamp(1, 8);
            for dx in -step..=step {
                for dy in -step..=step {
                    if dx == 0 && dy == 0 {
                        continue;
                    }
                    let nx = (btx as i64 + dx).clamp(0, max_tile_idx as i64) as u64;
                    let ny = (bty as i64 + dy).clamp(0, max_tile_idx as i64) as u64;
                    if loaded_tiles.contains(&(nx, ny)) || next_tiles_set.contains(&(nx, ny)) {
                        continue;
                    }
                    let (lon_w, lat_n) = tile_pixel_to_lonlat(max_z, nx, ny, 0.0, 0.0, 1.0);
                    let (lon_e, lat_s) = tile_pixel_to_lonlat(max_z, nx, ny, 1.0, 1.0, 1.0);
                    let clat_u = bla.clamp(lat_s, lat_n);
                    let clon_u = blo.clamp(lon_w, lon_e);
                    if haversine_m(bla, blo, clat_u, clon_u) <= rem_m {
                        let clat_o = lat.clamp(lat_s, lat_n);
                        let clon_o = lon.clamp(lon_w, lon_e);
                        if haversine_m(lat, lon, clat_o, clon_o) <= radius_m {
                            next_tiles_set.insert((nx, ny));
                        }
                    }
                }
            }
        }

        if next_tiles_set.is_empty() {
            break;
        }
        if loaded_tiles.len() + next_tiles_set.len() > max_tiles || wave + 1 == MAX_ISO_WAVES {
            truncated = true;
            break;
        }
        wave_tiles.clear();
        for (nx, ny) in next_tiles_set {
            loaded_tiles.insert((nx, ny));
            wave_tiles.push((max_z, nx, ny));
        }
    }

    // Compute exact reached_count and max_radius_m in Rust, and deduplicate large
    // point clouds (>= 200 nodes) into 1 representative point per concave_boundary
    // base lattice cell PLUS the 4 exact bbox extremals. Because every coarsening
    // step doubles cell size by 2^k, floor(x / (2^k * c)) == floor(floor(x / c) / 2^k),
    // guaranteeing 100% identical concave_boundary, bbox, area_km2, and stats with
    // ~99% fewer Python tuples allocated.
    let mut reached_indices: Vec<usize> = Vec::new();
    let mut max_radius_m: f64 = 0.0;
    let mut min_lat_i: usize = 0;
    let mut max_lat_i: usize = 0;
    let mut min_lon_i: usize = 0;
    let mut max_lon_i: usize = 0;
    for i in 0..lats.len() {
        if dist[i] <= max_seconds {
            if reached_indices.is_empty() {
                min_lat_i = i;
                max_lat_i = i;
                min_lon_i = i;
                max_lon_i = i;
            } else {
                if lats[i] < lats[min_lat_i] {
                    min_lat_i = i;
                }
                if lats[i] > lats[max_lat_i] {
                    max_lat_i = i;
                }
                if lons[i] < lons[min_lon_i] {
                    min_lon_i = i;
                }
                if lons[i] > lons[max_lon_i] {
                    max_lon_i = i;
                }
            }
            let d = haversine_m(lat, lon, lats[i], lons[i]);
            if d > max_radius_m {
                max_radius_m = d;
            }
            reached_indices.push(i);
        }
    }
    let reached_count = reached_indices.len();
    let sampled_coords: Vec<(f64, f64)> = if reached_count < 200 {
        reached_indices.iter().map(|&i| (lats[i], lons[i])).collect()
    } else {
        let cell_m = (max_radius_m.max(1.0) / 40.0).max(60.0);
        let mpd_lat = 110_540.0;
        let mpd_lon = 111_320.0 * lat.to_radians().cos().max(1e-6);
        let cell_lat_deg = cell_m / mpd_lat;
        let cell_lon_deg = cell_m / mpd_lon;
        let mut seen_cells: HashSet<(i32, i32)> = HashSet::with_capacity(2048);
        let mut pts: Vec<(f64, f64)> = Vec::with_capacity(2048);
        for &ei in &[min_lat_i, max_lat_i, min_lon_i, max_lon_i] {
            let cx = ((lons[ei] - lon) / cell_lon_deg).floor() as i32;
            let cy = ((lats[ei] - lat) / cell_lat_deg).floor() as i32;
            seen_cells.insert((cx, cy));
            pts.push((lats[ei], lons[ei]));
        }
        for &i in &reached_indices {
            let cx = ((lons[i] - lon) / cell_lon_deg).floor() as i32;
            let cy = ((lats[i] - lat) / cell_lat_deg).floor() as i32;
            if seen_cells.insert((cx, cy)) {
                pts.push((lats[i], lons[i]));
            }
        }
        pts
    };

    Ok(Some((
        lats.len(),
        reached_count,
        max_radius_m,
        sampled_coords,
        truncated,
    )))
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
) -> Result<Option<(usize, usize, f64, Vec<(f64, f64)>, bool)>, String> {
    runtime().block_on(isochrone_pmtiles_async(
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
        PathBuf::from(cache_dir),
        max_tiles,
    ))
}

/// Extract curved LineString geometries ONLY for the winning `seg_key`s on a
/// shortest path from the ~5-15 already-loaded tiles touching the route (~2-3ms).
fn extract_winning_seg_shapes(
    tiles_by_xy: &HashMap<(u64, u64), Arc<CachedTransportTile>>,
    path_tiles: &HashSet<(u64, u64)>,
    z: u8,
    wanted_keys: &FastU64Set,
) -> FastU64Map<Vec<(f64, f64)>> {
    let mut shapes: FastU64Map<Vec<(f64, f64)>> =
        HashMap::with_capacity_and_hasher(wanted_keys.len(), FastU64BuildHasher::default());
    for &(tx, ty) in path_tiles {
        let Some(td) = tiles_by_xy.get(&(tx, ty)) else {
            continue;
        };
        if td.raw_mvt.is_empty() {
            continue;
        }
        let mvt_owned;
        let mvt: &[u8] = if td.tile_comp == 2 {
            let Ok(dec) = gunzip(&td.raw_mvt) else {
                continue;
            };
            mvt_owned = dec;
            &mvt_owned
        } else {
            &td.raw_mvt
        };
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
                let mut layer_name: &str = "";
                let mut extent: f64 = 4096.0;
                let mut keys: Vec<&str> = Vec::new();
                let mut vals: Vec<Option<&str>> = Vec::new();
                let mut raw_features: Vec<&[u8]> = Vec::new();

                while lp < layer_bytes.len() {
                    let Some(lt) = read_varint(layer_bytes, &mut lp) else {
                        break;
                    };
                    match (lt >> 3, lt & 7) {
                        (1, 2) => {
                            let Some(n) = read_varint(layer_bytes, &mut lp) else {
                                break;
                            };
                            let e = (lp + n as usize).min(layer_bytes.len());
                            layer_name = std::str::from_utf8(&layer_bytes[lp..e]).unwrap_or("");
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
                            keys.push(std::str::from_utf8(&layer_bytes[lp..e]).unwrap_or(""));
                            lp = e;
                        }
                        (4, 2) => {
                            let Some(n) = read_varint(layer_bytes, &mut lp) else {
                                break;
                            };
                            let e = (lp + n as usize).min(layer_bytes.len());
                            let vb = &layer_bytes[lp..e];
                            let mut vp = 0;
                            let mut sval: Option<&str> = None;
                            while vp < vb.len() {
                                let Some(vt) = read_varint(vb, &mut vp) else {
                                    break;
                                };
                                if (vt >> 3) == 1 && (vt & 7) == 2 {
                                    if let Some(sn) = read_varint(vb, &mut vp) {
                                        let se = (vp + sn as usize).min(vb.len());
                                        sval = std::str::from_utf8(&vb[vp..se]).ok();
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
                            if skip_pb_field(layer_bytes, &mut lp, lt & 7).is_none() {
                                break;
                            }
                        }
                    }
                }

                if layer_name != "segment" {
                    continue;
                }
                let Some(k_id) = keys.iter().position(|&k| k == "id") else {
                    continue;
                };
                let mut tags: Vec<usize> = Vec::with_capacity(24);
                let mut geom_cmds: Vec<u32> = Vec::with_capacity(32);

                for feat in raw_features {
                    tags.clear();
                    geom_cmds.clear();
                    let mut fp = 0;
                    while fp < feat.len() {
                        let Some(ft) = read_varint(feat, &mut fp) else {
                            break;
                        };
                        match (ft >> 3, ft & 7) {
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
                                if skip_pb_field(feat, &mut fp, ft & 7).is_none() {
                                    break;
                                }
                            }
                        }
                    }
                    let mut matched_key: Option<u64> = None;
                    for pair in tags.chunks_exact(2) {
                        if pair[0] == k_id {
                            if let Some(Some(sid)) = vals.get(pair[1]) {
                                let sk = fnv1a_u64(sid);
                                if wanted_keys.contains(&sk) {
                                    matched_key = Some(sk);
                                }
                            }
                            break;
                        }
                    }
                    let Some(sk) = matched_key else { continue };
                    let paths = decode_mvt_geom(&geom_cmds);
                    if let Some(line) = paths.iter().max_by_key(|p| p.len()) {
                        if line.len() > 2 {
                            let pts: Vec<(f64, f64)> = line
                                .iter()
                                .map(|&(px, py)| {
                                    let (lo, la) = tile_pixel_to_lonlat(z, tx, ty, px, py, extent);
                                    (la, lo)
                                })
                                .collect();
                            let keep = shapes
                                .get(&sk)
                                .map_or(true, |prev| pts.len() > prev.len());
                            if keep {
                                shapes.insert(sk, pts);
                            }
                        }
                    }
                }
            } else if skip_pb_field(mvt, &mut pos, wt).is_none() {
                break;
            }
        }
    }
    shapes
}

#[allow(clippy::too_many_arguments)]
async fn route_pmtiles_async(
    url: String,
    root_bytes: Vec<u8>,
    from_lat: f64,
    from_lon: f64,
    to_lat: f64,
    to_lon: f64,
    radius_m: f64,
    excluded_classes: Vec<String>,
    mode: String,
    respects_oneway: bool,
    bake_time: bool,
    dijkstra_speed: f64,
    want_path: bool,
    want_shapes: bool,
    cache_dir: PathBuf,
    max_tiles: usize,
) -> Result<Option<(f64, f64, Vec<(f64, f64, f64)>)>, String> {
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

    let mid_lat = (from_lat + to_lat) * 0.5;
    let mid_lon = (from_lon + to_lon) * 0.5;
    let dlat = radius_m / 111_320.0;
    let dlon = radius_m / (111_320.0 * mid_lat.to_radians().cos().abs().max(1e-6));
    if mid_lon - dlon < -180.0 || mid_lon + dlon > 180.0 {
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
    let mut excl_sorted = excluded_classes.clone();
    excl_sorted.sort();
    let cache_key = format!(
        "{url_hash}_{mode}_{respects_oneway}_{bake_time}_{}",
        excl_sorted.join(",")
    );
    let pm_cache = cache_dir.join("pmtiles").join(&url_hash);
    let excluded: HashSet<String> = excluded_classes.into_iter().collect();

    let (x0f, y1f) = lonlat_to_tile_f(mid_lon - dlon, mid_lat - dlat, max_z);
    let (x1f, y0f) = lonlat_to_tile_f(mid_lon + dlon, mid_lat + dlat, max_z);
    let (x0, x1) = (x0f.floor() as u64, x1f.floor() as u64);
    let (y0, y1) = (y0f.floor() as u64, y1f.floor() as u64);

    let straight_m = haversine_m(from_lat, from_lon, to_lat, to_lon);
    let ellipse_limit = straight_m * 1.45 + 3_000.0;

    let mut ellipse_tiles: Vec<(u8, u64, u64)> = Vec::new();
    let mut circle_extra_tiles: Vec<(u8, u64, u64)> = Vec::new();
    for x in x0..=x1 {
        for y in y0..=y1 {
            let (lon_w, lat_n) = tile_pixel_to_lonlat(max_z, x, y, 0.0, 0.0, 1.0);
            let (lon_e, lat_s) = tile_pixel_to_lonlat(max_z, x, y, 1.0, 1.0, 1.0);
            let clat_m = mid_lat.clamp(lat_s, lat_n);
            let clon_m = mid_lon.clamp(lon_w, lon_e);
            if haversine_m(mid_lat, mid_lon, clat_m, clon_m) > radius_m {
                continue;
            }
            let clat_a = from_lat.clamp(lat_s, lat_n);
            let clon_a = from_lon.clamp(lon_w, lon_e);
            let clat_b = to_lat.clamp(lat_s, lat_n);
            let clon_b = to_lon.clamp(lon_w, lon_e);
            let d_ab = haversine_m(from_lat, from_lon, clat_a, clon_a)
                + haversine_m(to_lat, to_lon, clat_b, clon_b);
            if d_ab <= ellipse_limit {
                ellipse_tiles.push((max_z, x, y));
            } else {
                circle_extra_tiles.push((max_z, x, y));
            }
        }
    }
    if ellipse_tiles.is_empty() || ellipse_tiles.len() > max_tiles {
        return Ok(None);
    }

    use std::cmp::Ordering;
    use std::collections::BinaryHeap;

    #[derive(Copy, Clone)]
    struct AStarState {
        f_cost: f64,
        g_cost: f64,
        node: usize,
    }
    impl PartialEq for AStarState {
        fn eq(&self, other: &Self) -> bool {
            self.f_cost == other.f_cost && self.node == other.node
        }
    }
    impl Eq for AStarState {}
    impl Ord for AStarState {
        fn cmp(&self, other: &Self) -> Ordering {
            other
                .f_cost
                .total_cmp(&self.f_cost)
                .then_with(|| self.node.cmp(&other.node))
        }
    }
    impl PartialOrd for AStarState {
        fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
            Some(self.cmp(other))
        }
    }

    let mut connectors: FastU64Map<(f64, f64)> =
        HashMap::with_capacity_and_hasher(65_536, FastU64BuildHasher::default());
    let mut seen_segs: FastU64Set =
        HashSet::with_capacity_and_hasher(65_536, FastU64BuildHasher::default());
    let mut pending_pairs: Vec<(u64, u64, f64, bool, bool, u64)> = Vec::new();
    let mut node_index: FastU64Map<usize> =
        HashMap::with_capacity_and_hasher(65_536, FastU64BuildHasher::default());
    let mut lats: Vec<f64> = Vec::with_capacity(65_536);
    let mut lons: Vec<f64> = Vec::with_capacity(65_536);
    let mut adj: Vec<Vec<(u32, f64, f64, u64)>> = Vec::with_capacity(65_536);
    let mut undir: Vec<Vec<u32>> = Vec::with_capacity(65_536);

    let mut max_heur_speed = if bake_time { 40.0 } else { dijkstra_speed };
    let max_tile_idx = (1u64 << max_z) - 1;
    let mut loaded_tiles: HashSet<(u64, u64)> = HashSet::new();
    let mut tiles_by_xy: HashMap<(u64, u64), Arc<CachedTransportTile>> = HashMap::new();

    // Wave 0 = elliptical corridor (~60% fewer tiles than full circle);
    // Wave 1 (only if needed) = remaining circle tiles for large detours.
    for wave in 0..2 {
        let wave_tiles = if wave == 0 {
            &ellipse_tiles
        } else {
            if circle_extra_tiles.is_empty()
                || ellipse_tiles.len() + circle_extra_tiles.len() > max_tiles
            {
                return Ok(None);
            }
            &circle_extra_tiles
        };
        for &(_, tx, ty) in wave_tiles {
            loaded_tiles.insert((tx, ty));
        }

        let tiles_data = fetch_cached_transport_tiles_async(
            &url,
            &cache_key,
            &root_entries,
            leaf_off,
            tile_off,
            internal_comp,
            tile_comp,
            wave_tiles,
            &pm_cache,
            &excluded,
            &mode,
            respects_oneway,
            bake_time,
        )
        .await?;

        for ((tx, ty), td) in &tiles_data {
            if bake_time && td.max_speed_m_s > max_heur_speed {
                max_heur_speed = td.max_speed_m_s;
            }
            if want_shapes {
                tiles_by_xy.insert((*tx, *ty), td.clone());
            }
            for &(cid, la, lo) in &td.connectors {
                connectors.entry(cid).or_insert((la, lo));
            }
        }

        let get_or_add = |cid: u64,
                          la: f64,
                          lo: f64,
                          node_index: &mut FastU64Map<usize>,
                          lats: &mut Vec<f64>,
                          lons: &mut Vec<f64>,
                          adj: &mut Vec<Vec<(u32, f64, f64, u64)>>,
                          undir: &mut Vec<Vec<u32>>|
         -> usize {
            if let Some(&idx) = node_index.get(&cid) {
                return idx;
            }
            let idx = lats.len();
            node_index.insert(cid, idx);
            lats.push(la);
            lons.push(lo);
            adj.push(Vec::new());
            undir.push(Vec::new());
            idx
        };

        let add_pair = |ca: u64,
                        cb: u64,
                        spd: f64,
                        fwd: bool,
                        bwd: bool,
                        sk: u64,
                        connectors: &FastU64Map<(f64, f64)>,
                        node_index: &mut FastU64Map<usize>,
                        lats: &mut Vec<f64>,
                        lons: &mut Vec<f64>,
                        adj: &mut Vec<Vec<(u32, f64, f64, u64)>>,
                        undir: &mut Vec<Vec<u32>>|
         -> bool {
            let (Some(&(la_a, lo_a)), Some(&(la_b, lo_b))) = (connectors.get(&ca), connectors.get(&cb))
            else {
                return false;
            };
            let na = get_or_add(ca, la_a, lo_a, node_index, lats, lons, adj, undir);
            let nb = get_or_add(cb, la_b, lo_b, node_index, lats, lons, adj, undir);
            if na == nb {
                return true;
            }
            let len_m = haversine_m(la_a, lo_a, la_b, lo_b);
            let w_s = (len_m / spd) / dijkstra_speed;
            undir[na].push(nb as u32);
            undir[nb].push(na as u32);
            if fwd {
                adj[na].push((nb as u32, w_s, len_m, sk));
            }
            if bwd {
                adj[nb].push((na as u32, w_s, len_m, sk));
            }
            true
        };

        if !pending_pairs.is_empty() {
            let mut still_pending = Vec::new();
            for (ca, cb, spd, fwd, bwd, sk) in pending_pairs.drain(..) {
                if !add_pair(
                    ca,
                    cb,
                    spd,
                    fwd,
                    bwd,
                    sk,
                    &connectors,
                    &mut node_index,
                    &mut lats,
                    &mut lons,
                    &mut adj,
                    &mut undir,
                ) {
                    still_pending.push((ca, cb, spd, fwd, bwd, sk));
                }
            }
            pending_pairs = still_pending;
        }

        for (_, td) in &tiles_data {
            for seg in &td.segments {
                if !seen_segs.insert(seg.seg_key) {
                    continue;
                }
                let s = seg.cid_start as usize;
                let e = s + seg.cid_len as usize;
                for w in td.seg_cids[s..e].windows(2) {
                    if !add_pair(
                        w[0],
                        w[1],
                        seg.speed_m_s,
                        seg.fwd,
                        seg.bwd,
                        seg.seg_key,
                        &connectors,
                        &mut node_index,
                        &mut lats,
                        &mut lons,
                        &mut adj,
                        &mut undir,
                    ) {
                        pending_pairs.push((w[0], w[1], seg.speed_m_s, seg.fwd, seg.bwd, seg.seg_key));
                    }
                }
            }
        }

        let n = lats.len();
        if n == 0 {
            continue;
        }

        let snap_point = |qlat: f64, qlon: f64| -> Option<usize> {
            let mut cands: Vec<(f64, usize)> = Vec::new();
            for i in 0..n {
                let d = haversine_m(qlat, qlon, lats[i], lons[i]);
                if d <= 1500.0 {
                    cands.push((d, i));
                }
            }
            if cands.is_empty() {
                return None;
            }
            cands.sort_by(|a, b| a.0.total_cmp(&b.0));
            let min_comp = 20.min(n);
            let mut visited_stamp = vec![0u32; n];
            let mut stamp = 0u32;
            let mut queue: Vec<usize> = Vec::with_capacity(min_comp + 4);
            for &(_, cand) in cands.iter().take(64) {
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
                    return Some(cand);
                }
            }
            Some(cands[0].1)
        };

        let (Some(src), Some(dst)) = (snap_point(from_lat, from_lon), snap_point(to_lat, to_lon))
        else {
            continue;
        };
        if src == dst {
            let pts = if want_path {
                vec![(lats[src], lons[src], 0.0)]
            } else {
                Vec::new()
            };
            return Ok(Some((0.0, 0.0, pts)));
        }
        if adj[src].is_empty() {
            return Ok(Some((-1.0, -1.0, Vec::new())));
        }

        let dst_lat = lats[dst];
        let dst_lon = lons[dst];
        let mut g_cost = vec![f64::INFINITY; n];
        let mut dist_m = vec![0.0f64; n];
        let mut parent: Vec<(usize, u64)> = if want_path {
            vec![(usize::MAX, 0); n]
        } else {
            Vec::new()
        };
        let mut heap: BinaryHeap<AStarState> = BinaryHeap::new();
        g_cost[src] = 0.0;
        let h0 = haversine_m(lats[src], lons[src], dst_lat, dst_lon) / max_heur_speed;
        heap.push(AStarState {
            f_cost: h0,
            g_cost: 0.0,
            node: src,
        });

        while let Some(AStarState { g_cost: gu, node: u, .. }) = heap.pop() {
            if u == dst {
                if !want_path {
                    return Ok(Some((gu, dist_m[dst], Vec::new())));
                }
                // Reconstruct winning node chain src -> ... -> dst
                let mut chain: Vec<(usize, u64)> = Vec::new();
                let mut cur = dst;
                while cur != src {
                    let (prev, sk) = parent[cur];
                    chain.push((cur, sk));
                    if prev == usize::MAX {
                        break;
                    }
                    cur = prev;
                }
                chain.push((src, 0));
                chain.reverse();

                if !want_shapes {
                    let pts: Vec<(f64, f64, f64)> = chain
                        .iter()
                        .map(|&(idx, _)| (lats[idx], lons[idx], dist_m[idx]))
                        .collect();
                    return Ok(Some((gu, dist_m[dst], pts)));
                }

                // Extract exact curved road geometries ONLY for winning segments on path
                let mut wanted_keys: FastU64Set =
                    HashSet::with_capacity_and_hasher(chain.len(), FastU64BuildHasher::default());
                let mut path_tiles: HashSet<(u64, u64)> = HashSet::new();
                for &(idx, sk) in &chain {
                    if sk != 0 {
                        wanted_keys.insert(sk);
                    }
                    let (xf, yf) = lonlat_to_tile_f(lons[idx], lats[idx], max_z);
                    path_tiles.insert((xf.floor() as u64, yf.floor() as u64));
                }
                let seg_shapes =
                    extract_winning_seg_shapes(&tiles_by_xy, &path_tiles, max_z, &wanted_keys);

                let mut pts: Vec<(f64, f64, f64)> = Vec::with_capacity(chain.len() * 3);
                pts.push((lats[src], lons[src], 0.0));
                for w in chain.windows(2) {
                    let u_idx = w[0].0;
                    let (v_idx, sk) = w[1];
                    let (la_a, lo_a, da) = (lats[u_idx], lons[u_idx], dist_m[u_idx]);
                    let (la_b, lo_b, db) = (lats[v_idx], lons[v_idx], dist_m[v_idx]);
                    if let Some(poly) = seg_shapes.get(&sk) {
                        let mut ia = 0usize;
                        let mut best_a = f64::INFINITY;
                        let mut ib = 0usize;
                        let mut best_b = f64::INFINITY;
                        for (pi, &(pla, plo)) in poly.iter().enumerate() {
                            let d1 = haversine_m(la_a, lo_a, pla, plo);
                            if d1 < best_a {
                                best_a = d1;
                                ia = pi;
                            }
                            let d2 = haversine_m(la_b, lo_b, pla, plo);
                            if d2 < best_b {
                                best_b = d2;
                                ib = pi;
                            }
                        }
                        if best_a <= 30.0 && best_b <= 30.0 && ia != ib {
                            if ia < ib {
                                let span = (ib - ia) as f64;
                                for pi in (ia + 1)..ib {
                                    let frac = (pi - ia) as f64 / span;
                                    pts.push((poly[pi].0, poly[pi].1, da + frac * (db - da)));
                                }
                            } else {
                                let span = (ia - ib) as f64;
                                for pi in ((ib + 1)..ia).rev() {
                                    let frac = (ia - pi) as f64 / span;
                                    pts.push((poly[pi].0, poly[pi].1, da + frac * (db - da)));
                                }
                            }
                        }
                    }
                    pts.push((la_b, lo_b, db));
                }
                return Ok(Some((gu, dist_m[dst], pts)));
            }
            if gu > g_cost[u] {
                continue;
            }
            for &(nxt, w_s, len_m, sk) in &adj[u] {
                let ni = nxt as usize;
                let ng = gu + w_s;
                if ng < g_cost[ni] {
                    g_cost[ni] = ng;
                    dist_m[ni] = dist_m[u] + len_m;
                    if want_path {
                        parent[ni] = (u, sk);
                    }
                    let h = haversine_m(lats[ni], lons[ni], dst_lat, dst_lon) / max_heur_speed;
                    heap.push(AStarState {
                        f_cost: ng + h,
                        g_cost: ng,
                        node: ni,
                    });
                }
            }
        }

        // If every forward-reachable node from src lies strictly inside loaded tiles
        // (none on an unloaded tile boundary), no larger radius can ever reach dst.
        let mut touched_boundary = false;
        for u in 0..n {
            if !g_cost[u].is_finite() {
                continue;
            }
            let (xf, yf) = lonlat_to_tile_f(lons[u], lats[u], max_z);
            let (utx, uty) = (xf.floor() as u64, yf.floor() as u64);
            let is_b = (-1i64..=1).any(|dx| {
                (-1i64..=1).any(|dy| {
                    if dx == 0 && dy == 0 {
                        return false;
                    }
                    let nx = (utx as i64 + dx).clamp(0, max_tile_idx as i64) as u64;
                    let ny = (uty as i64 + dy).clamp(0, max_tile_idx as i64) as u64;
                    !loaded_tiles.contains(&(nx, ny))
                })
            });
            if is_b {
                touched_boundary = true;
                break;
            }
        }
        if !touched_boundary {
            return Ok(Some((-1.0, -1.0, Vec::new())));
        }
    }

    Ok(None)
}

#[allow(clippy::too_many_arguments)]
pub fn route_pmtiles(
    url: String,
    root_bytes: Vec<u8>,
    from_lat: f64,
    from_lon: f64,
    to_lat: f64,
    to_lon: f64,
    radius_m: f64,
    excluded_classes: Vec<String>,
    mode: String,
    respects_oneway: bool,
    bake_time: bool,
    dijkstra_speed: f64,
    want_path: bool,
    want_shapes: bool,
    cache_dir: String,
    max_tiles: usize,
) -> Result<Option<(f64, f64, Vec<(f64, f64, f64)>)>, String> {
    runtime().block_on(route_pmtiles_async(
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
        PathBuf::from(cache_dir),
        max_tiles,
    ))
}

#[cfg(test)]
mod tests {
    use super::{
        fold_accents, parse_oneway_allowed, parse_speed_limit_fast, parse_speed_limit_m_s,
        zxy_to_tile_id,
    };

    #[test]
    fn fold_accents_matches_diacritic_variants() {
        assert_eq!(fold_accents("Café"), "cafe");
        assert_eq!(fold_accents("CAFE"), "cafe");
        assert_eq!(fold_accents("München"), "munchen");
        assert_eq!(fold_accents("São Paulo"), "sao paulo");
        assert_eq!(fold_accents("Crème Brûlée"), "creme brulee");
        assert_eq!(fold_accents("Phở Hà Nội"), "pho ha noi");
        assert_eq!(fold_accents("Łódź"), "lodz");
        // NFD decomposed "Cafe\u{0301}"
        assert_eq!(fold_accents("Cafe\u{0301}"), "cafe");
        // Non-Latin scripts pass through untouched
        assert_eq!(fold_accents("渋谷駅"), "渋谷駅");
    }

    #[test]
    fn speed_limit_parsers_agree_regardless_of_key_order() {
        let kmh_a = r#"[{"max_speed":{"value":130,"unit":"km/h"}}]"#;
        let kmh_b = r#"[{"max_speed":{"unit":"km/h","value":130}}]"#;
        let mph_a = r#"[{"max_speed":{"value":85,"unit":"mph"}}]"#;
        let mph_b = r#"[{"max_speed":{"unit":"mph","value":85}}]"#;

        let s_ka = parse_speed_limit_fast(kmh_a).unwrap();
        let s_kb = parse_speed_limit_fast(kmh_b).unwrap();
        let s_kc = parse_speed_limit_m_s(kmh_a).unwrap();
        assert!((s_ka - 130.0 / 3.6).abs() < 1e-6);
        assert!((s_ka - s_kb).abs() < 1e-9);
        assert!((s_ka - s_kc).abs() < 1e-9);

        let s_ma = parse_speed_limit_fast(mph_a).unwrap();
        let s_mb = parse_speed_limit_fast(mph_b).unwrap();
        let s_mc = parse_speed_limit_m_s(mph_b).unwrap();
        assert!((s_ma - 85.0 * 0.44704).abs() < 1e-6);
        assert!((s_ma - s_mb).abs() < 1e-9);
        assert!((s_ma - s_mc).abs() < 1e-9);

        // Partial `between` ranges must be skipped (mirrors routing._covers_whole_segment)
        let partial = r#"[{"max_speed":{"unit":"km/h","value":30},"between":[0.0,0.6]},{"max_speed":{"unit":"km/h","value":5},"between":[0.6,1.0]}]"#;
        assert_eq!(parse_speed_limit_fast(partial), None);
        assert_eq!(parse_speed_limit_m_s(partial), None);

        let whole = r#"[{"max_speed":{"unit":"km/h","value":50},"between":[0.0,1.0]}]"#;
        assert!((parse_speed_limit_fast(whole).unwrap() - 50.0 / 3.6).abs() < 1e-6);
    }

    #[test]
    fn oneway_parser_handles_heading_and_modes() {
        let bwd_denied = r#"[{"access_type":"denied","when":{"heading":"backward"}}]"#;
        assert_eq!(parse_oneway_allowed(bwd_denied, "drive"), (true, false));

        let fwd_denied = r#"[{"access_type":"denied","when":{"heading":"forward"}}]"#;
        assert_eq!(parse_oneway_allowed(fwd_denied, "drive"), (false, true));

        let motor_only =
            r#"[{"access_type":"denied","when":{"heading":"backward","mode":["motor_vehicle"]}}]"#;
        assert_eq!(parse_oneway_allowed(motor_only, "drive"), (true, false));
        assert_eq!(parse_oneway_allowed(motor_only, "bike"), (true, true));
    }

    #[test]
    fn hilbert_tile_ids_are_distinct_and_ordered() {
        assert_eq!(zxy_to_tile_id(0, 0, 0), 0);
        assert_eq!(zxy_to_tile_id(1, 0, 0), 1);
        assert_ne!(zxy_to_tile_id(14, 100, 200), zxy_to_tile_id(14, 101, 200));
    }
}
