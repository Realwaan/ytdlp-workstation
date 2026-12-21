use crate::sniffer::{http_client_with_headers, resolve_relative_url_impl, tokio_runtime};
use bytes::Bytes;
use futures_util::future::{select, Either};
use futures_util::{stream, StreamExt};
use pyo3::exceptions::PyIOError;
use pyo3::prelude::*;
use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use std::pin::pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::Notify;

const HLS_WRITE_BUF_SIZE: usize = 16 * 1024 * 1024; // 16 MiB sequential coalescing buffer

/// RAII guard that immediately aborts the spawned Tokio producer task (and all in-flight
/// segment HTTP sockets/sleeps inside `buffered(window)`) on drop.
struct AbortOnDrop(tokio::task::JoinHandle<()>);

impl Drop for AbortOnDrop {
    fn drop(&mut self) {
        self.0.abort();
    }
}

#[pyclass(frozen, get_all)]
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RustM3u8Variant {
    pub url: String,
    pub bandwidth: u64,
    pub width: u32,
    pub height: u32,
    pub codecs: String,
}

#[pyclass(frozen, get_all)]
#[derive(Clone, Debug, PartialEq)]
pub struct RustM3u8Segment {
    pub index: usize,
    pub url: String,
    pub duration: f64,
    pub byte_offset: Option<u64>,
    pub byte_length: Option<u64>,
}

#[pyclass(frozen, get_all)]
#[derive(Clone, Debug, PartialEq)]
pub struct RustM3u8Manifest {
    pub is_master: bool,
    pub is_encrypted: bool,
    pub is_live: bool,
    pub has_separate_audio: bool,
    pub has_discontinuity: bool,
    pub init_segment_url: Option<String>,
    pub init_byte_offset: Option<u64>,
    pub init_byte_length: Option<u64>,
    pub variants: Vec<RustM3u8Variant>,
    pub segments: Vec<RustM3u8Segment>,
    pub total_duration: f64,
}

/// Extract the value of `KEY=VALUE` or `KEY="VALUE"` from an M3U8 attribute list.
fn extract_m3u8_attr<'a>(attrs: &'a str, key: &str) -> Option<&'a str> {
    let mut rest = attrs;
    while !rest.is_empty() {
        rest = rest.trim_start_matches(|c: char| c == ',' || c.is_ascii_whitespace());
        if rest.is_empty() {
            break;
        }
        let eq_pos = rest.find('=')?;
        let k = rest[..eq_pos].trim();
        let after_eq = &rest[eq_pos + 1..];

        let (val, next_rest) = if let Some(stripped) = after_eq.strip_prefix('"') {
            let end_q = stripped.find('"')?;
            (&stripped[..end_q], &stripped[end_q + 1..])
        } else {
            match after_eq.find(',') {
                Some(comma) => (after_eq[..comma].trim(), &after_eq[comma + 1..]),
                None => (after_eq.trim(), ""),
            }
        };

        if k.eq_ignore_ascii_case(key) {
            return Some(val);
        }
        rest = next_rest;
    }
    None
}

fn parse_byterange_spec(spec: &str, running_offset: &mut u64) -> Option<(u64, u64)> {
    let spec = spec.trim().trim_matches('"');
    let (len_str, off_opt) = match spec.split_once('@') {
        Some((l, o)) => (l.trim(), Some(o.trim())),
        None => (spec, None),
    };
    let length = len_str.parse::<u64>().ok()?;
    let offset = match off_opt {
        Some(o) => o.parse::<u64>().ok()?,
        None => *running_offset,
    };
    *running_offset = offset.saturating_add(length);
    Some((offset, length))
}

/// Parse an HLS Master or Media `.m3u8` playlist per RFC 8216.
pub fn parse_m3u8_playlist_impl(content: &str, base_url: &str) -> Option<RustM3u8Manifest> {
    let trimmed = content.trim_start_matches('\u{feff}').trim();
    if !trimmed.starts_with("#EXTM3U") {
        return None;
    }

    let mut is_master = false;
    let mut is_encrypted = false;
    let mut has_endlist = false;
    let mut is_vod_type = false;
    let mut has_separate_audio = false;
    let mut has_discontinuity = false;

    let mut init_segment_url: Option<String> = None;
    let mut init_byte_offset: Option<u64> = None;
    let mut init_byte_length: Option<u64> = None;

    let mut variants: Vec<RustM3u8Variant> = Vec::new();
    let mut segments: Vec<RustM3u8Segment> = Vec::new();

    let mut pending_stream_inf: Option<(u64, u32, u32, String)> = None;
    let mut pending_duration: Option<f64> = None;
    let mut pending_byterange: Option<(u64, u64)> = None;
    let mut running_byterange_offset: u64 = 0;

    for raw_line in trimmed.lines() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }

        if let Some(attrs) = line.strip_prefix("#EXT-X-STREAM-INF:") {
            is_master = true;
            let bw = extract_m3u8_attr(attrs, "BANDWIDTH")
                .or_else(|| extract_m3u8_attr(attrs, "AVERAGE-BANDWIDTH"))
                .and_then(|s| s.parse::<u64>().ok())
                .unwrap_or(0);

            let (w, h) = extract_m3u8_attr(attrs, "RESOLUTION")
                .and_then(|res| res.split_once('x').or_else(|| res.split_once('X')))
                .map(|(ws, hs)| {
                    (
                        ws.trim().parse::<u32>().unwrap_or(0),
                        hs.trim().parse::<u32>().unwrap_or(0),
                    )
                })
                .unwrap_or((0, 0));

            let codecs = extract_m3u8_attr(attrs, "CODECS")
                .unwrap_or("")
                .to_string();

            pending_stream_inf = Some((bw, w, h, codecs));
            continue;
        }

        if let Some(attrs) = line.strip_prefix("#EXT-X-MEDIA:") {
            let mtype = extract_m3u8_attr(attrs, "TYPE").unwrap_or("");
            let uri = extract_m3u8_attr(attrs, "URI").unwrap_or("");
            if mtype.eq_ignore_ascii_case("AUDIO") && !uri.is_empty() {
                has_separate_audio = true;
            }
            continue;
        }

        if let Some(attrs) = line.strip_prefix("#EXT-X-KEY:") {
            let method = extract_m3u8_attr(attrs, "METHOD").unwrap_or("NONE");
            if !method.eq_ignore_ascii_case("NONE") {
                is_encrypted = true;
            }
            continue;
        }

        if line.starts_with("#EXT-X-DISCONTINUITY") {
            has_discontinuity = true;
            continue;
        }

        if let Some(attrs) = line.strip_prefix("#EXT-X-MAP:") {
            if let Some(uri) = extract_m3u8_attr(attrs, "URI") {
                let resolved = resolve_relative_url_impl(base_url, uri);
                if !resolved.is_empty() {
                    if let Some(ref existing) = init_segment_url {
                        if existing != &resolved {
                            has_discontinuity = true;
                        }
                    } else {
                        init_segment_url = Some(resolved);
                        if let Some(br_str) = extract_m3u8_attr(attrs, "BYTERANGE") {
                            let mut dummy_off = 0u64;
                            if let Some((off, len)) = parse_byterange_spec(br_str, &mut dummy_off) {
                                init_byte_offset = Some(off);
                                init_byte_length = Some(len);
                            }
                        }
                    }
                }
            }
            continue;
        }

        if let Some(rest) = line.strip_prefix("#EXTINF:") {
            let dur_str = rest.split(',').next().unwrap_or("0").trim();
            let dur = dur_str.parse::<f64>().unwrap_or(0.0).max(0.0);
            pending_duration = Some(dur);
            continue;
        }

        if let Some(br_spec) = line.strip_prefix("#EXT-X-BYTERANGE:") {
            pending_byterange = parse_byterange_spec(br_spec, &mut running_byterange_offset);
            continue;
        }

        if let Some(ptype) = line.strip_prefix("#EXT-X-PLAYLIST-TYPE:") {
            if ptype.trim().eq_ignore_ascii_case("VOD") {
                is_vod_type = true;
            }
            continue;
        }

        if line.starts_with("#EXT-X-ENDLIST") {
            has_endlist = true;
            continue;
        }

        if line.starts_with('#') {
            continue;
        }

        let resolved_uri = resolve_relative_url_impl(base_url, line);
        if resolved_uri.is_empty() {
            continue;
        }

        if let Some((bw, w, h, codecs)) = pending_stream_inf.take() {
            variants.push(RustM3u8Variant {
                url: resolved_uri,
                bandwidth: bw,
                width: w,
                height: h,
                codecs,
            });
        } else if pending_duration.is_some() || !is_master {
            let dur = pending_duration.take().unwrap_or(0.0);
            let (byte_offset, byte_length) = match pending_byterange.take() {
                Some((o, l)) => (Some(o), Some(l)),
                None => (None, None),
            };
            let idx = segments.len();
            segments.push(RustM3u8Segment {
                index: idx,
                url: resolved_uri,
                duration: dur,
                byte_offset,
                byte_length,
            });
        }
    }

    variants.sort_by(|a, b| b.height.cmp(&a.height).then_with(|| b.bandwidth.cmp(&a.bandwidth)));

    let total_duration: f64 = segments.iter().map(|s| s.duration).sum();
    let is_live = !is_master && !segments.is_empty() && !has_endlist && !is_vod_type;

    Some(RustM3u8Manifest {
        is_master,
        is_encrypted,
        is_live,
        has_separate_audio,
        has_discontinuity,
        init_segment_url,
        init_byte_offset,
        init_byte_length,
        variants,
        segments,
        total_duration,
    })
}

fn codec_preference_score(codecs: &str, pref: &str) -> i32 {
    let low = codecs.to_ascii_lowercase();
    match pref {
        "compatibility" | "compat" => {
            if low.contains("avc1") {
                3
            } else if low.contains("hev1") || low.contains("hvc1") {
                2
            } else if low.is_empty() {
                1
            } else {
                0
            }
        }
        "quality" => {
            if low.contains("av01") {
                4
            } else if low.contains("vp09") || low.contains("vp9") {
                3
            } else if low.contains("hev1") || low.contains("hvc1") {
                2
            } else if low.contains("avc1") {
                1
            } else {
                0
            }
        }
        _ => 0,
    }
}

pub fn select_best_variant<'a>(
    variants: &'a [RustM3u8Variant],
    max_height: Option<u32>,
    codec_pref: Option<&str>,
) -> Option<&'a RustM3u8Variant> {
    if variants.is_empty() {
        return None;
    }
    let pref = codec_pref.unwrap_or("auto");
    let eligible: Vec<&RustM3u8Variant> = if let Some(target_h) = max_height.filter(|&h| h > 0) {
        let within: Vec<&RustM3u8Variant> = variants
            .iter()
            .filter(|v| v.height > 0 && v.height <= target_h)
            .collect();
        if !within.is_empty() {
            within
        } else if variants.iter().all(|v| v.height > target_h) {
            return variants.last();
        } else {
            variants.iter().collect()
        }
    } else {
        variants.iter().collect()
    };

    eligible.into_iter().max_by(|a, b| {
        a.height
            .cmp(&b.height)
            .then_with(|| codec_preference_score(&a.codecs, pref).cmp(&codec_preference_score(&b.codecs, pref)))
            .then_with(|| a.bandwidth.cmp(&b.bandwidth))
    })
}

async fn sleep_or_cancel(delay_ms: u64, cancelled: &AtomicBool, notify: &Notify) -> bool {
    if cancelled.load(Ordering::Relaxed) {
        return true;
    }
    let cancel_fut = pin!(notify.notified());
    let sleep_fut = pin!(tokio::time::sleep(Duration::from_millis(delay_ms)));
    match select(cancel_fut, sleep_fut).await {
        Either::Left(_) => true,
        Either::Right(_) => cancelled.load(Ordering::Relaxed),
    }
}

async fn fetch_bytes_with_retry(
    client: &reqwest::Client,
    url: &str,
    headers: &reqwest::header::HeaderMap,
    byte_range: Option<(u64, u64)>,
    timeout: Duration,
    max_retries: u32,
    cancelled: &AtomicBool,
    cancel_notify: &Notify,
) -> Result<(Bytes, String), String> {
    let mut attempt = 0u32;
    loop {
        if cancelled.load(Ordering::Relaxed) {
            return Err("cancelled".to_string());
        }

        let mut req = client.get(url).headers(headers.clone()).timeout(timeout);
        if let Some((offset, length)) = byte_range {
            if length > 0 {
                let end_inclusive = offset.saturating_add(length - 1);
                req = req.header(
                    reqwest::header::RANGE,
                    format!("bytes={}-{}", offset, end_inclusive),
                );
            }
        }

        let send_res = {
            let cancel_fut = pin!(cancel_notify.notified());
            let req_fut = pin!(req.send());
            match select(cancel_fut, req_fut).await {
                Either::Left(_) => return Err("cancelled".to_string()),
                Either::Right((r, _)) => r,
            }
        };

        match send_res {
            Ok(resp) => {
                let status = resp.status();
                if status.is_success() {
                    let final_url = resp.url().to_string();
                    let body_res = {
                        let cancel_fut = pin!(cancel_notify.notified());
                        let body_fut = pin!(resp.bytes());
                        match select(cancel_fut, body_fut).await {
                            Either::Left(_) => return Err("cancelled".to_string()),
                            Either::Right((b, _)) => b,
                        }
                    };
                    match body_res {
                        Ok(b) => return Ok((b, final_url)),
                        Err(e) if attempt < max_retries => {
                            let delay_ms = (200u64.saturating_mul(1u64 << attempt.min(5))).min(5000);
                            if sleep_or_cancel(delay_ms, cancelled, cancel_notify).await {
                                return Err("cancelled".to_string());
                            }
                            attempt += 1;
                            let _ = e;
                            continue;
                        }
                        Err(e) => return Err(format!("segment body error: {}", e)),
                    }
                } else if (status.is_server_error() || status.as_u16() == 429) && attempt < max_retries {
                    let delay_ms = (250u64.saturating_mul(1u64 << attempt.min(5))).min(5000);
                    if sleep_or_cancel(delay_ms, cancelled, cancel_notify).await {
                        return Err("cancelled".to_string());
                    }
                    attempt += 1;
                    continue;
                } else {
                    return Err(format!("HTTP {}", status.as_u16()));
                }
            }
            Err(e) => {
                if attempt < max_retries && !cancelled.load(Ordering::Relaxed) {
                    let delay_ms = (200u64.saturating_mul(1u64 << attempt.min(5))).min(5000);
                    if sleep_or_cancel(delay_ms, cancelled, cancel_notify).await {
                        return Err("cancelled".to_string());
                    }
                    attempt += 1;
                    continue;
                }
                return Err(format!("request failed: {}", e));
            }
        }
    }
}

/// Download a VOD unencrypted HLS `.m3u8` stream directly into `output_path` with sliding-window
/// HTTP/2 segment concurrency and zero temporary fragment files on disk.
#[allow(clippy::too_many_arguments)]
pub fn download_hls_stream_py(
    py: Python<'_>,
    manifest_url: &str,
    output_path: &str,
    headers: HashMap<String, String>,
    max_height: Option<u32>,
    codec_pref: Option<&str>,
    concurrency: usize,
    max_retries: u32,
    timeout_secs: f64,
    progress_interval_ms: u64,
    check_cancelled: Option<Py<PyAny>>,
    on_progress: Option<Py<PyAny>>,
) -> PyResult<(String, u64, usize, usize)> {
    let client = http_client_with_headers();
    let mut header_map = reqwest::header::HeaderMap::new();
    for (k, v) in &headers {
        let clean_k = k.trim();
        let clean_v = v.replace(['\r', '\n'], "").trim().to_string();
        if let (Ok(hname), Ok(hval)) = (
            reqwest::header::HeaderName::from_bytes(clean_k.as_bytes()),
            reqwest::header::HeaderValue::from_str(&clean_v),
        ) {
            header_map.insert(hname, hval);
        }
    }
    if !header_map.contains_key(reqwest::header::ORIGIN) {
        if let Some(ref_val) = header_map
            .get(reqwest::header::REFERER)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| url::Url::parse(s).ok())
        {
            if let Some(host) = ref_val.host_str() {
                if let Ok(orig_hv) =
                    reqwest::header::HeaderValue::from_str(&format!("{}://{}", ref_val.scheme(), host))
                {
                    header_map.insert(reqwest::header::ORIGIN, orig_hv);
                }
            }
        }
    }

    let timeout = Duration::from_secs_f64(timeout_secs.clamp(2.0, 120.0));
    let cancelled = Arc::new(AtomicBool::new(false));
    let cancel_notify = Arc::new(Notify::new());
    let pref_owned = codec_pref.map(str::to_string);

    let resolved_manifest = py.allow_threads(|| {
        tokio_runtime().block_on(async {
            let (raw_bytes, final_url) = fetch_bytes_with_retry(
                client,
                manifest_url,
                &header_map,
                None,
                timeout,
                3,
                &cancelled,
                &cancel_notify,
            )
            .await
            .map_err(|e| format!("manifest-fetch:{}", e))?;

            let text = String::from_utf8_lossy(&raw_bytes);
            let parsed = parse_m3u8_playlist_impl(&text, &final_url)
                .ok_or_else(|| "not-m3u8".to_string())?;

            if parsed.is_master {
                if parsed.has_separate_audio {
                    return Err("separate-audio-rendition".to_string());
                }
                let variant = select_best_variant(&parsed.variants, max_height, pref_owned.as_deref())
                    .ok_or_else(|| "empty-master-variants".to_string())?;
                let (media_bytes, media_final_url) = fetch_bytes_with_retry(
                    client,
                    &variant.url,
                    &header_map,
                    None,
                    timeout,
                    3,
                    &cancelled,
                    &cancel_notify,
                )
                .await
                .map_err(|e| format!("variant-fetch:{}", e))?;
                let media_text = String::from_utf8_lossy(&media_bytes);
                parse_m3u8_playlist_impl(&media_text, &media_final_url)
                    .ok_or_else(|| "invalid-media-m3u8".to_string())
            } else {
                Ok(parsed)
            }
        })
    });

    let media = match resolved_manifest {
        Ok(m) => m,
        Err(reason) => return Ok((format!("fallback:{}", reason), 0, 0, 0)),
    };

    if media.is_encrypted {
        return Ok(("fallback:encrypted-hls".to_string(), 0, 0, 0));
    }
    if media.is_live {
        return Ok(("fallback:live-hls".to_string(), 0, 0, 0));
    }
    if media.has_discontinuity {
        return Ok(("fallback:discontinuity-hls".to_string(), 0, 0, 0));
    }
    if media.is_master || media.segments.is_empty() {
        return Ok(("fallback:no-segments".to_string(), 0, 0, 0));
    }

    let total_segments = media.segments.len();
    let out_path = PathBuf::from(output_path);
    if let Some(parent) = out_path.parent() {
        let _ = fs::create_dir_all(parent);
    }

    let raw_file = File::create(&out_path)
        .map_err(|e| PyIOError::new_err(format!("Failed creating '{}': {}", output_path, e)))?;
    let mut writer = BufWriter::with_capacity(HLS_WRITE_BUF_SIZE, raw_file);
    let mut written_bytes: u64 = 0;

    if let Some(ref init_url) = media.init_segment_url {
        let init_range = match (media.init_byte_offset, media.init_byte_length) {
            (Some(o), Some(l)) => Some((o, l)),
            _ => None,
        };
        let init_res = py.allow_threads(|| {
            tokio_runtime().block_on(fetch_bytes_with_retry(
                client,
                init_url,
                &header_map,
                init_range,
                timeout,
                max_retries,
                &cancelled,
                &cancel_notify,
            ))
        });
        match init_res {
            Ok((init_bytes, _)) => {
                writer
                    .write_all(&init_bytes)
                    .map_err(|e| PyIOError::new_err(format!("Init write error: {}", e)))?;
                written_bytes += init_bytes.len() as u64;
            }
            Err(reason) => {
                drop(writer);
                let _ = fs::remove_file(&out_path);
                return Ok((format!("fallback:init-failed:{}", reason), 0, 0, total_segments));
            }
        }
    }

    let window = concurrency.clamp(1, 32);
    let start_instant = Instant::now();
    let mut last_ui_instant: Option<Instant> = None;
    let min_interval = Duration::from_millis(progress_interval_ms);
    let mut completed_segments: usize = 0;

    let (tx, mut rx) = tokio::sync::mpsc::channel::<Result<Bytes, String>>(window * 2);
    let segments_owned = media.segments;
    let headers_arc = Arc::new(header_map);
    let cancelled_worker = Arc::clone(&cancelled);
    let notify_worker = Arc::clone(&cancel_notify);

    let producer_handle = tokio_runtime().spawn(async move {
        let mut ordered_stream = stream::iter(segments_owned.into_iter().map(|seg| {
            let hdrs = Arc::clone(&headers_arc);
            let cancel_tok = Arc::clone(&cancelled_worker);
            let notify_tok = Arc::clone(&notify_worker);
            let br = match (seg.byte_offset, seg.byte_length) {
                (Some(o), Some(l)) => Some((o, l)),
                _ => None,
            };
            async move {
                fetch_bytes_with_retry(
                    client,
                    &seg.url,
                    &hdrs,
                    br,
                    timeout,
                    max_retries,
                    &cancel_tok,
                    &notify_tok,
                )
                .await
                .map(|(b, _)| b)
            }
        }))
        .buffered(window);

        while let Some(seg_res) = ordered_stream.next().await {
            if cancelled_worker.load(Ordering::Relaxed) {
                break;
            }
            let is_err = seg_res.is_err();
            if tx.send(seg_res).await.is_err() || is_err {
                break;
            }
        }
    });
    let _abort_guard = AbortOnDrop(producer_handle);

    let mut failed_err: Option<String> = None;

    loop {
        if let Some(ref cancel_cb) = check_cancelled {
            let is_cancelled: bool = cancel_cb.bind(py).call0()?.extract()?;
            if is_cancelled {
                cancelled.store(true, Ordering::Relaxed);
                cancel_notify.notify_waiters();
                break;
            }
        }

        let next_item = py.allow_threads(|| {
            tokio_runtime().block_on(async {
                tokio::time::timeout(Duration::from_millis(200), rx.recv()).await
            })
        });

        let seg_bytes = match next_item {
            Err(_elapsed) => continue,
            Ok(None) => break,
            Ok(Some(Ok(b))) => b,
            Ok(Some(Err(err_msg))) => {
                cancelled.store(true, Ordering::Relaxed);
                cancel_notify.notify_waiters();
                failed_err = Some(err_msg);
                break;
            }
        };

        py.allow_threads(|| writer.write_all(&seg_bytes))
            .map_err(|e| PyIOError::new_err(format!("Failed writing HLS segment: {}", e)))?;

        written_bytes = written_bytes.saturating_add(seg_bytes.len() as u64);
        completed_segments += 1;

        let should_emit = completed_segments == 1
            || completed_segments == total_segments
            || last_ui_instant.map_or(true, |t| t.elapsed() >= min_interval);

        if should_emit {
            last_ui_instant = Some(Instant::now());
            if let Some(ref prog_cb) = on_progress {
                let elapsed = start_instant.elapsed().as_secs_f64().max(0.001);
                let speed_bps = (written_bytes as f64) / elapsed;
                let est_total = if completed_segments > 0 {
                    ((written_bytes as f64) * (total_segments as f64 / completed_segments as f64))
                        as u64
                } else {
                    written_bytes
                };
                let rem_bytes = est_total.saturating_sub(written_bytes);
                let eta_secs = if speed_bps > 1.0 {
                    (rem_bytes as f64 / speed_bps) as u64
                } else {
                    0
                };
                prog_cb.bind(py).call1((
                    written_bytes,
                    est_total,
                    speed_bps,
                    eta_secs,
                    completed_segments,
                    total_segments,
                ))?;
            }
        }
    }

    drop(_abort_guard);

    if cancelled.load(Ordering::Relaxed) && failed_err.is_none() {
        drop(writer);
        let _ = fs::remove_file(&out_path);
        return Ok(("cancelled".to_string(), written_bytes, completed_segments, total_segments));
    }

    if let Some(err) = failed_err {
        drop(writer);
        let _ = fs::remove_file(&out_path);
        return Ok((
            format!("fallback:segment-error:{}", err),
            written_bytes,
            completed_segments,
            total_segments,
        ));
    }

    py.allow_threads(|| writer.flush())
        .map_err(|e| PyIOError::new_err(format!("Failed flushing HLS file: {}", e)))?;

    Ok(("ok".to_string(), written_bytes, completed_segments, total_segments))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_master_playlist_and_codec_preferences() {
        let m3u8 = r#"#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,CODECS="av01.0.08M.08,mp4a.40.2"
1080p_av1.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5500000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080p_h264.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
720p/index.m3u8
"#;
        let parsed = parse_m3u8_playlist_impl(m3u8, "https://stream.example.com/movies/master.m3u8").unwrap();
        assert!(parsed.is_master);
        assert_eq!(parsed.variants.len(), 3);

        let v_qual = select_best_variant(&parsed.variants, Some(1080), Some("quality")).unwrap();
        assert!(v_qual.url.ends_with("1080p_av1.m3u8"));

        let v_compat = select_best_variant(&parsed.variants, Some(1080), Some("compatibility")).unwrap();
        assert!(v_compat.url.ends_with("1080p_h264.m3u8"));

        let v720 = select_best_variant(&parsed.variants, Some(720), None).unwrap();
        assert_eq!(v720.height, 720);
    }

    #[test]
    fn parses_media_playlist_with_fmp4_map_and_byterange() {
        let m3u8 = r#"#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MAP:URI="init.mp4",BYTERANGE="720@0"
#EXTINF:6.006,
#EXT-X-BYTERANGE:1000@720
main.m4s
#EXTINF:5.500,
#EXT-X-BYTERANGE:2000
main.m4s
#EXT-X-ENDLIST
"#;
        let parsed = parse_m3u8_playlist_impl(m3u8, "https://cdn.example.com/vod/stream.m3u8").unwrap();
        assert!(!parsed.is_master);
        assert!(!parsed.is_encrypted);
        assert!(!parsed.is_live);
        assert!(!parsed.has_discontinuity);
        assert_eq!(parsed.segments.len(), 2);
        assert_eq!(parsed.segments[1].byte_offset, Some(1720));
    }

    #[test]
    fn detects_encryption_discontinuity_and_separate_audio() {
        let enc_m3u8 = "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k.bin\"\n#EXTINF:4.0,\ns1.ts\n#EXT-X-ENDLIST\n";
        assert!(parse_m3u8_playlist_impl(enc_m3u8, "https://cdn.example/a.m3u8").unwrap().is_encrypted);

        let disc_m3u8 = "#EXTM3U\n#EXTINF:4.0,\ns1.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4.0,\ns2.ts\n#EXT-X-ENDLIST\n";
        assert!(parse_m3u8_playlist_impl(disc_m3u8, "https://cdn.example/d.m3u8").unwrap().has_discontinuity);

        let sep_audio = "#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",URI=\"a.m3u8\"\n#EXT-X-STREAM-INF:BANDWIDTH=3000000,AUDIO=\"aud\"\nv.m3u8\n";
        assert!(parse_m3u8_playlist_impl(sep_audio, "https://cdn.example/m.m3u8").unwrap().has_separate_audio);
    }
}
