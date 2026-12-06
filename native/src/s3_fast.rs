//! Fast HTTP/2 coalesced S3 Parquet row-group slicer.
//!
//! Fetches only the row groups whose `bbox` statistics intersect a query box
//! over a shared HTTP/2 connection pool (with hedged retries against S3 tail
//! stalls) and packs them into a compact, standalone local Parquet file with a
//! rewritten Thrift footer. DuckDB then reads the local file in milliseconds
//! with zero SQL changes, zero sparse-file holes (safe on Windows NTFS), zero
//! unfetched row groups in the footer, and zero page decompression in Rust.

use parquet::file::metadata::{
    ColumnChunkMetaData, FileMetaData, ParquetMetaData, ParquetMetaDataReader,
    ParquetMetaDataWriter, RowGroupMetaData,
};
use parquet::file::statistics::Statistics;
use parquet::schema::types::{SchemaDescriptor, Type};
use reqwest::Client;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::runtime::Runtime;

const SUFFIX_FETCH_BYTES: u64 = 2 * 1024 * 1024; // 2 MiB: covers all Overture footers (520-1950 KiB) in 1 RTT
const COALESCE_GAP_BYTES: u64 = 128 * 1024; // merge column chunks / row groups within 128 KiB
const HEDGE_DELAY_MS: u64 = 600; // launch cross-connection hedged retry if an S3 GET stalls > 600ms
const REQUEST_TIMEOUT_S: u64 = 8;
const NUM_CLIENTS: usize = 6;

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);
static REQ_SEQ: AtomicU64 = AtomicU64::new(0);
static RUNTIME: OnceLock<Runtime> = OnceLock::new();
static CLIENTS: OnceLock<Vec<Client>> = OnceLock::new();

pub(crate) fn runtime() -> &'static Runtime {
    RUNTIME.get_or_init(|| {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(4)
            .enable_all()
            .build()
            .expect("failed to build tokio runtime")
    })
}

fn client_pool() -> &'static [Client] {
    CLIENTS.get_or_init(|| {
        (0..NUM_CLIENTS)
            .map(|_| {
                Client::builder()
                    .timeout(Duration::from_secs(REQUEST_TIMEOUT_S))
                    .connect_timeout(Duration::from_secs(4))
                    .tcp_nodelay(true)
                    .pool_max_idle_per_host(16)
                    .build()
                    .expect("failed to build reqwest client")
            })
            .collect()
    })
}

pub(crate) fn client() -> &'static Client {
    let idx = REQ_SEQ.fetch_add(1, Ordering::Relaxed) as usize % NUM_CLIENTS;
    &client_pool()[idx]
}

fn s3_to_https(url: &str) -> Option<String> {
    if let Some(rest) = url.strip_prefix("s3://overturemaps-us-west-2/") {
        Some(format!(
            "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/{rest}"
        ))
    } else if url.starts_with("https://") || url.starts_with("http://") {
        Some(url.to_string())
    } else {
        None
    }
}

pub(crate) fn sha256_hex16(input: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(input.as_bytes());
    let digest = hasher.finalize();
    let mut out = String::with_capacity(16);
    for b in &digest[..8] {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

/// Issue an HTTP Range GET with cross-connection hedged retry if the primary
/// stalls past HEDGE_DELAY_MS (600ms), avoiding HTTP/2 TCP head-of-line stalls
/// and recovering cleanly from transient proxy/TLS resets without falling back.
pub(crate) async fn get_range_hedged(
    _client: &Client,
    url: &str,
    range_header: &str,
) -> Result<(Vec<u8>, Option<String>), String> {
    async fn do_once(
        client: &Client,
        url: &str,
        range_header: &str,
    ) -> Result<(Vec<u8>, Option<String>), String> {
        let resp = client
            .get(url)
            .header("Range", range_header)
            .send()
            .await
            .map_err(|e| format!("http send error: {e}"))?;
        let status = resp.status();
        if !status.is_success() && status.as_u16() != 206 {
            return Err(format!("http status {status} for {url}"));
        }
        let content_range = resp
            .headers()
            .get("content-range")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_string());
        let bytes = resp
            .bytes()
            .await
            .map_err(|e| format!("http body error: {e}"))?;
        Ok((bytes.to_vec(), content_range))
    }

    let pool = client_pool();
    let idx = REQ_SEQ.fetch_add(1, Ordering::Relaxed) as usize;
    let c1 = &pool[idx % NUM_CLIENTS];
    let c2 = &pool[(idx + 1) % NUM_CLIENTS];
    let c3 = &pool[(idx + 2) % NUM_CLIENTS];
    let c4 = &pool[(idx + 3) % NUM_CLIENTS];
    let c5 = &pool[(idx + 4) % NUM_CLIENTS];
    let c6 = &pool[(idx + 5) % NUM_CLIENTS];

    let primary = do_once(c1, url, range_header);
    tokio::pin!(primary);

    let first_res = tokio::select! {
        res = &mut primary => res,
        _ = tokio::time::sleep(Duration::from_millis(HEDGE_DELAY_MS)) => {
            let hedge = do_once(c2, url, range_header);
            tokio::pin!(hedge);
            tokio::select! {
                res = &mut primary => {
                    if res.is_ok() { res } else { hedge.await }
                }
                res = &mut hedge => {
                    if res.is_ok() { res } else { primary.await }
                }
            }
        }
    };
    if first_res.is_ok() {
        return first_res;
    }

    // Second hedged pair on two fresh TCP/TLS clients.
    tokio::time::sleep(Duration::from_millis(100)).await;
    let r2_a = do_once(c3, url, range_header);
    let r2_b = do_once(c4, url, range_header);
    tokio::pin!(r2_a);
    tokio::pin!(r2_b);
    let second_res = tokio::select! {
        res = &mut r2_a => {
            if res.is_ok() { res } else { r2_b.await }
        }
        res = &mut r2_b => {
            if res.is_ok() { res } else { r2_a.await }
        }
    };
    if second_res.is_ok() {
        return second_res;
    }

    // Third hedged pair after a brief backoff to outlast transient proxy/TLS bursts.
    tokio::time::sleep(Duration::from_millis(350)).await;
    let r3_a = do_once(c5, url, range_header);
    let r3_b = do_once(c6, url, range_header);
    tokio::pin!(r3_a);
    tokio::pin!(r3_b);
    tokio::select! {
        res = &mut r3_a => {
            if res.is_ok() { res } else { r3_b.await }
        }
        res = &mut r3_b => {
            if res.is_ok() { res } else { r3_a.await }
        }
    }
}

fn parse_total_from_content_range(cr: &str) -> Option<u64> {
    // Format: "bytes 742902848-744999999/745000000"
    let (_, total_str) = cr.rsplit_once('/')?;
    total_str.trim().parse::<u64>().ok()
}

/// Load (file_size, footer_plus_trailer_bytes) from disk cache or fetch in 1 suffix GET.
async fn get_footer(
    client: &Client,
    https_url: &str,
    file_hash: &str,
    footers_dir: &Path,
) -> Result<(u64, Vec<u8>), String> {
    let meta_path = footers_dir.join(format!("{file_hash}.meta"));
    if let Ok(raw) = fs::read(&meta_path) {
        if raw.len() >= 16 {
            let file_size = u64::from_le_bytes(raw[..8].try_into().unwrap());
            return Ok((file_size, raw[8..].to_vec()));
        }
    }

    let range_hdr = format!("bytes=-{SUFFIX_FETCH_BYTES}");
    let (tail, cr) = get_range_hedged(client, https_url, &range_hdr).await?;
    if tail.len() < 8 || &tail[tail.len() - 4..] != b"PAR1" {
        return Err("invalid parquet trailer".to_string());
    }
    let file_size = cr
        .as_deref()
        .and_then(parse_total_from_content_range)
        .unwrap_or(tail.len() as u64);
    let footer_len =
        u32::from_le_bytes(tail[tail.len() - 8..tail.len() - 4].try_into().unwrap()) as usize;
    let needed = footer_len + 8;

    let footer_all = if tail.len() >= needed {
        tail[tail.len() - needed..].to_vec()
    } else {
        // Footer larger than SUFFIX_FETCH_BYTES: fetch the exact footer range
        let start = file_size
            .checked_sub(needed as u64)
            .ok_or_else(|| "footer larger than file".to_string())?;
        let exact_hdr = format!("bytes={start}-{}", file_size - 1);
        let (full, _) = get_range_hedged(client, https_url, &exact_hdr).await?;
        full
    };

    // Persist footer atomically for 0-RTT reuse across future queries and restarts
    if fs::create_dir_all(footers_dir).is_ok() {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = footers_dir.join(format!("{file_hash}.{}.{seq}.tmp", std::process::id()));
        if let Ok(mut f) = File::create(&tmp) {
            let ok = f.write_all(&file_size.to_le_bytes()).is_ok()
                && f.write_all(&footer_all).is_ok();
            if ok {
                if fs::rename(&tmp, &meta_path).is_err() {
                    let _ = fs::remove_file(&tmp);
                }
            } else {
                let _ = fs::remove_file(&tmp);
            }
        }
    }

    Ok((file_size, footer_all))
}

fn stat_min_f64(stats: &Statistics) -> Option<f64> {
    match stats {
        Statistics::Float(s) => s.min_opt().map(|v| *v as f64),
        Statistics::Double(s) => s.min_opt().copied(),
        _ => None,
    }
}

fn stat_max_f64(stats: &Statistics) -> Option<f64> {
    match stats {
        Statistics::Float(s) => s.max_opt().map(|v| *v as f64),
        Statistics::Double(s) => s.max_opt().copied(),
        _ => None,
    }
}

/// Inspect Parquet metadata and return `(metadata, matching_rg_ids, coalesced_byte_ranges)`.
/// When `columns` is Some, only column chunks whose top-level column name is in
/// `columns` are fetched and included in the rewritten compact Parquet schema.
fn intersecting_rg_ranges(
    footer_all: &[u8],
    xmin: f64,
    ymin: f64,
    xmax: f64,
    ymax: f64,
    columns: Option<&[String]>,
) -> Result<(ParquetMetaData, Vec<usize>, Vec<(u64, u64)>), String> {
    if footer_all.len() < 8 {
        return Err("footer too short".to_string());
    }
    let thrift_bytes = &footer_all[..footer_all.len() - 8];
    let metadata = ParquetMetaDataReader::decode_metadata(thrift_bytes)
        .map_err(|e| format!("parquet metadata decode failed: {e}"))?;

    let mut matching_rgs = Vec::new();
    let mut raw_ranges: Vec<(u64, u64)> = Vec::new();

    for (rg_idx, rg) in metadata.row_groups().iter().enumerate() {
        let (mut rxmin, mut rymin, mut rxmax, mut rymax) = (None, None, None, None);
        let mut rg_start = u64::MAX;
        let mut rg_end = 0u64;
        let mut col_ranges: Vec<(u64, u64)> = Vec::new();

        for col in rg.columns() {
            let parts = col.column_path().parts();
            if parts.len() == 2 && parts[0] == "bbox" {
                if let Some(stats) = col.statistics() {
                    match parts[1].as_str() {
                        "xmin" => rxmin = stat_min_f64(stats),
                        "ymin" => rymin = stat_min_f64(stats),
                        "xmax" => rxmax = stat_max_f64(stats),
                        "ymax" => rymax = stat_max_f64(stats),
                        _ => {}
                    }
                }
            }
            let data_off = col.data_page_offset() as u64;
            let start = match col.dictionary_page_offset() {
                Some(d) if d > 0 && (d as u64) < data_off => d as u64,
                _ => data_off,
            };
            let end = start + col.compressed_size() as u64;
            if let Some(wanted) = columns {
                if let Some(top) = parts.first() {
                    if wanted.iter().any(|w| w == top) && start < end {
                        col_ranges.push((start, end));
                    }
                }
            } else {
                if start < rg_start {
                    rg_start = start;
                }
                if end > rg_end {
                    rg_end = end;
                }
            }
        }

        let intersects = match (rxmin, rymin, rxmax, rymax) {
            (Some(x0), Some(y0), Some(x1), Some(y1)) => {
                x1 >= xmin && x0 <= xmax && y1 >= ymin && y0 <= ymax
            }
            // Conservative: missing bbox stats means row group cannot be pruned
            _ => true,
        };

        if intersects {
            if columns.is_some() {
                if !col_ranges.is_empty() {
                    matching_rgs.push(rg_idx);
                    raw_ranges.extend(col_ranges);
                }
            } else if rg_start < rg_end {
                matching_rgs.push(rg_idx);
                raw_ranges.push((rg_start, rg_end));
            }
        }
    }

    // Coalesce adjacent/overlapping ranges within COALESCE_GAP_BYTES
    raw_ranges.sort_unstable();
    let mut coalesced: Vec<(u64, u64)> = Vec::new();
    for (s, e) in raw_ranges {
        if let Some(last) = coalesced.last_mut() {
            if s <= last.1 + COALESCE_GAP_BYTES {
                if e > last.1 {
                    last.1 = e;
                }
                continue;
            }
        }
        coalesced.push((s, e));
    }

    Ok((metadata, matching_rgs, coalesced))
}

fn slice_from_fetched<'a>(
    fetched: &'a [(u64, Vec<u8>)],
    start: u64,
    len: usize,
) -> Result<&'a [u8], String> {
    let end = start
        .checked_add(len as u64)
        .ok_or_else(|| "column byte range overflow".to_string())?;
    for (rs, data) in fetched {
        let re = rs + data.len() as u64;
        if *rs <= start && end <= re {
            let off = (start - *rs) as usize;
            return Ok(&data[off..off + len]);
        }
    }
    Err(format!(
        "fetched ranges missing column bytes {start}..{end}"
    ))
}

/// Write a compact, non-sparse standalone Parquet file containing ONLY `rg_ids`
/// (and only `columns` if specified), with updated Thrift page offsets and
/// out-of-band index offsets cleared.
fn write_compact_parquet(
    tmp_path: &Path,
    metadata: &ParquetMetaData,
    rg_ids: &[usize],
    columns: Option<&[String]>,
    fetched: &[(u64, Vec<u8>)],
) -> Result<(), String> {
    let orig_file_meta = metadata.file_metadata();
    let (new_schema_descr, new_kv_meta) = if let Some(wanted) = columns {
        let orig_schema = orig_file_meta.schema();
        let kept_fields: Vec<Arc<Type>> = orig_schema
            .get_fields()
            .iter()
            .filter(|f| wanted.iter().any(|w| w == f.name()))
            .cloned()
            .collect();
        if kept_fields.is_empty() {
            return Err("no matching columns in schema".to_string());
        }
        let pruned_root = Type::group_type_builder(orig_schema.name())
            .with_fields(kept_fields)
            .build()
            .map_err(|e| format!("build pruned schema: {e}"))?;
        let keep_geo = wanted.iter().any(|w| w == "geometry");
        let kv = orig_file_meta.key_value_metadata().map(|kvs| {
            kvs.iter()
                .filter(|kv| kv.key != "ARROW:schema" && (keep_geo || kv.key != "geo"))
                .cloned()
                .collect()
        });
        (Arc::new(SchemaDescriptor::new(Arc::new(pruned_root))), kv)
    } else {
        (
            orig_file_meta.schema_descr_ptr(),
            orig_file_meta.key_value_metadata().cloned(),
        )
    };

    let f = File::create(tmp_path).map_err(|e| format!("create tmp: {e}"))?;
    let mut writer = BufWriter::new(f);
    writer
        .write_all(b"PAR1")
        .map_err(|e| format!("write PAR1: {e}"))?;
    let mut cur_offset: u64 = 4;

    let mut new_rgs: Vec<RowGroupMetaData> = Vec::with_capacity(rg_ids.len());
    for (new_rg_idx, &orig_rg_idx) in rg_ids.iter().enumerate() {
        let orig_rg = metadata.row_group(orig_rg_idx);
        let new_rg_start = cur_offset;
        let mut new_cols: Vec<ColumnChunkMetaData> =
            Vec::with_capacity(new_schema_descr.num_columns());
        let mut new_col_idx = 0usize;
        let mut total_uncompressed: i64 = 0;

        for col in orig_rg.columns() {
            if let Some(wanted) = columns {
                let keep = col
                    .column_path()
                    .parts()
                    .first()
                    .is_some_and(|top| wanted.iter().any(|w| w == top));
                if !keep {
                    continue;
                }
            }
            if new_col_idx >= new_schema_descr.num_columns() {
                return Err("column count mismatch while rewriting parquet".to_string());
            }
            let orig_data_off = col.data_page_offset() as u64;
            let orig_dict_off = match col.dictionary_page_offset() {
                Some(d) if d > 0 && (d as u64) < orig_data_off => Some(d as u64),
                _ => None,
            };
            let col_start = orig_dict_off.unwrap_or(orig_data_off);
            let col_len = col.compressed_size() as usize;
            let chunk_bytes = slice_from_fetched(fetched, col_start, col_len)?;
            writer
                .write_all(chunk_bytes)
                .map_err(|e| format!("write chunk: {e}"))?;

            let new_col_start = cur_offset;
            cur_offset += col_len as u64;
            let delta = new_col_start as i64 - col_start as i64;
            let new_data_off = col.data_page_offset() + delta;
            let new_dict_off = col.dictionary_page_offset().and_then(|d| {
                if d > 0
                    && (d as u64) >= col_start
                    && (d as u64) < col_start + col_len as u64
                {
                    Some(d + delta)
                } else {
                    None
                }
            });

            // parquet >= 57 dropped the to_thrift/from_thrift round trip; the
            // builder carries every other field (stats, encodings, sizes)
            // over unchanged. ColumnChunk.file_offset has no setter and keeps
            // the upstream value: the spec deprecates it and readers locate
            // pages through the data/dictionary page offsets set here.
            let new_col = col
                .clone()
                .into_builder()
                .set_data_page_offset(new_data_off)
                .set_dictionary_page_offset(new_dict_off)
                .set_index_page_offset(None)
                .set_bloom_filter_offset(None)
                .set_bloom_filter_length(None)
                .set_offset_index_offset(None)
                .set_offset_index_length(None)
                .set_column_index_offset(None)
                .set_column_index_length(None)
                .build()
                .map_err(|e| format!("rebuild column metadata: {e}"))?;
            total_uncompressed += col.uncompressed_size();
            new_col_idx += 1;
            new_cols.push(new_col);
        }

        if new_col_idx != new_schema_descr.num_columns() {
            return Err(format!(
                "rewritten row group column count mismatch: {new_col_idx} != {}",
                new_schema_descr.num_columns()
            ));
        }

        let new_rg = RowGroupMetaData::builder(new_schema_descr.clone())
            .set_column_metadata(new_cols)
            .set_num_rows(orig_rg.num_rows())
            .set_total_byte_size(total_uncompressed)
            .set_ordinal(new_rg_idx as i32)
            .set_file_offset(new_rg_start as i64)
            .build()
            .map_err(|e| format!("rebuild row group metadata: {e}"))?;
        new_rgs.push(new_rg);
    }

    let total_rows: i64 = new_rgs.iter().map(|rg| rg.num_rows()).sum();
    let new_file_meta = FileMetaData::new(
        orig_file_meta.version(),
        total_rows,
        orig_file_meta.created_by().map(str::to_string),
        new_kv_meta,
        new_schema_descr,
        None,
    );
    let new_metadata = ParquetMetaData::new(new_file_meta, new_rgs);
    ParquetMetaDataWriter::new(&mut writer, &new_metadata)
        .finish()
        .map_err(|e| format!("write compact parquet footer: {e}"))?;
    writer
        .flush()
        .map_err(|e| format!("flush compact parquet: {e}"))?;
    Ok(())
}

struct FilePlan {
    https_url: String,
    metadata: ParquetMetaData,
    rg_ids: Vec<usize>,
    slice_path: PathBuf,
    ranges: Vec<(u64, u64)>,
}

#[allow(clippy::too_many_arguments)]
async fn fetch_sparse_slices_async(
    urls: Vec<String>,
    xmin: f64,
    ymin: f64,
    xmax: f64,
    ymax: f64,
    cache_dir: PathBuf,
    max_rg_bytes: u64,
    columns: Option<Vec<String>>,
) -> Result<Option<Vec<String>>, String> {
    let client = client();
    let footers_dir = cache_dir.join("footers");
    let slices_dir = cache_dir.join("rg_slices");

    let mut https_urls = Vec::with_capacity(urls.len());
    for u in &urls {
        let Some(h) = s3_to_https(u) else {
            return Ok(None);
        };
        https_urls.push(h);
    }

    // Phase 1: resolve all footers in parallel (0 RTTs if cached on disk, 1 suffix GET if cold)
    let mut footer_tasks = Vec::with_capacity(https_urls.len());
    for h in &https_urls {
        let c = client.clone();
        let url = h.clone();
        let fhash = sha256_hex16(&url);
        let fdir = footers_dir.clone();
        footer_tasks.push(tokio::spawn(async move {
            let res = get_footer(&c, &url, &fhash, &fdir).await;
            (url, fhash, res)
        }));
    }

    let cols_sig = match &columns {
        Some(cols) => {
            let mut sorted = cols.clone();
            sorted.sort();
            sha256_hex16(&sorted.join(","))
        }
        None => "all".to_string(),
    };

    let mut plans: Vec<FilePlan> = Vec::new();
    let mut total_fetch_bytes: u64 = 0;

    for t in footer_tasks {
        let (https_url, file_hash, res) = t.await.map_err(|e| format!("join error: {e}"))?;
        let (_file_size, footer_all) = res?;
        let (metadata, rg_ids, ranges) =
            intersecting_rg_ranges(&footer_all, xmin, ymin, xmax, ymax, columns.as_deref())?;
        if rg_ids.is_empty() {
            continue;
        }
        let rg_key = rg_ids
            .iter()
            .map(|id| id.to_string())
            .collect::<Vec<_>>()
            .join("_");
        let slice_key = sha256_hex16(&format!("v2:{rg_key}:{cols_sig}"));
        let slice_path = slices_dir.join(format!("{file_hash}_{slice_key}.parquet"));
        if !slice_path.exists() {
            for (s, e) in &ranges {
                total_fetch_bytes = total_fetch_bytes.saturating_add(e - s);
            }
        }
        plans.push(FilePlan {
            https_url,
            metadata,
            rg_ids,
            slice_path,
            ranges,
        });
    }

    if plans.is_empty() {
        // No row group intersects bbox across all candidate files — let DuckDB
        // confirm on the upstream glob rather than returning an empty file list.
        return Ok(None);
    }
    if total_fetch_bytes > max_rg_bytes {
        return Ok(None);
    }

    fs::create_dir_all(&slices_dir).map_err(|e| format!("mkdir slices_dir failed: {e}"))?;

    // Phase 2: fetch all missing row-group byte ranges concurrently across all files over HTTP/2
    let mut fetch_tasks = Vec::new();
    for (plan_idx, plan) in plans.iter().enumerate() {
        if plan.slice_path.exists() {
            continue;
        }
        for &(s, e) in &plan.ranges {
            let c = client.clone();
            let url = plan.https_url.clone();
            fetch_tasks.push(tokio::spawn(async move {
                let hdr = format!("bytes={s}-{}", e - 1);
                let (data, _) = get_range_hedged(&c, &url, &hdr).await?;
                Ok::<(usize, u64, Vec<u8>), String>((plan_idx, s, data))
            }));
        }
    }

    let mut per_plan_chunks: Vec<Vec<(u64, Vec<u8>)>> =
        (0..plans.len()).map(|_| Vec::new()).collect();
    for t in fetch_tasks {
        let (plan_idx, offset, data) = t.await.map_err(|e| format!("join error: {e}"))??;
        per_plan_chunks[plan_idx].push((offset, data));
    }

    // Phase 3: materialize each missing compact Parquet slice atomically
    let mut out_paths = Vec::with_capacity(plans.len());
    for (plan_idx, plan) in plans.into_iter().enumerate() {
        if !plan.slice_path.exists() {
            let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
            let tmp_name = format!(
                "{}.{}.{seq}.tmp",
                plan.slice_path.file_name().unwrap().to_string_lossy(),
                std::process::id(),
            );
            let tmp_path = slices_dir.join(tmp_name);
            let write_res = write_compact_parquet(
                &tmp_path,
                &plan.metadata,
                &plan.rg_ids,
                columns.as_deref(),
                &per_plan_chunks[plan_idx],
            );
            if let Err(e) = write_res {
                let _ = fs::remove_file(&tmp_path);
                return Err(e);
            }
            if let Err(e) = fs::rename(&tmp_path, &plan.slice_path) {
                let _ = fs::remove_file(&tmp_path);
                if !plan.slice_path.exists() {
                    return Err(format!("rename compact parquet: {e}"));
                }
            }
        }
        out_paths.push(plan.slice_path.to_string_lossy().into_owned());
    }

    Ok(Some(out_paths))
}

#[allow(clippy::too_many_arguments)]
pub fn fetch_sparse_parquet_slices(
    urls: Vec<String>,
    xmin: f64,
    ymin: f64,
    xmax: f64,
    ymax: f64,
    cache_dir: String,
    max_rg_bytes: u64,
    columns: Option<Vec<String>>,
) -> Result<Option<Vec<String>>, String> {
    runtime().block_on(fetch_sparse_slices_async(
        urls,
        xmin,
        ymin,
        xmax,
        ymax,
        PathBuf::from(cache_dir),
        max_rg_bytes,
        columns,
    ))
}
