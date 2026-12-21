"""
Format and options builder for native yt_dlp.YoutubeDL and subprocess fallback.
Maps high-level presets and user settings into exact yt-dlp parameter dictionaries
and CLI flags. Shared resolution logic is centralized in _build_common_options
to avoid duplication between the two execution backends.
"""

__all__ = [
    "build_native_ytdlp_opts",
    "build_subprocess_command",
    "build_ytdlp_403_impersonate_cmd",
    "_build_common_options",
    "_resolve_preset",
    "_build_output_template",
    "_build_http_headers",
    "_build_subtitles_options",
]

import hashlib
import importlib.util
import re
import shutil
import urllib.parse
from pathlib import Path
from typing import Dict, Any, Tuple, List, Optional
from ..core.config import (
    FFMPEG_EXE, YTDLP_EXE, ARIA2C_EXE, BASE_DIR, DEFAULT_DOWNLOAD_DIR,
    get_ytdlp_cli_prefix, parallel_fragments, speed_limit,
)
from ..core.presets import get_preset, resolve_format_sort
from ..core.state import DownloadJob
from ..extractors.referer import auto_detect_referer, is_mainstream_platform
from ..extractors.title_detector import detect_stream_title, extract_resolution_tag
from ..utils.system import sanitize_filename

CHROME_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


def _inject_no_watermark_filter(format_str: str) -> str:
    """Inject format_note!*=watermarked filter to prefer unwatermarked streams."""
    if not format_str or "[format_note" in format_str:
        return format_str
    parts = format_str.split("/")
    filtered_parts = []
    for part in parts:
        if "+" in part:
            v_part, a_part = part.split("+", 1)
            filtered_parts.append(f"{v_part}[format_note!*=watermarked]+{a_part}")
        elif part.startswith(("b", "best", "bv")):
            filtered_parts.append(f"{part}[format_note!*=watermarked]")
        else:
            filtered_parts.append(part)
    combined = "/".join(filtered_parts)
    if combined != format_str:
        return f"{combined}/{format_str}"
    return format_str


def _is_generic_stream_url(url: str, referer: Optional[str] = None) -> bool:
    """Return True if URL is a generic HLS/DASH/cloud stream whose yt-dlp ID is not globally unique."""
    if referer:
        return True
    base = (url or "").split("?")[0].lower()
    return base.endswith((".m3u8", ".mpd", ".ts")) or any(
        tok in base for tok in ("/hls/", "/m3u8/", "/vd/")
    )


def _resolve_preset(job: DownloadJob, config: Dict[str, Any]) -> Tuple[int, Dict[str, Any], str]:
    """Resolve the effective preset id, preset dict, and preset name for a job."""
    preset_id = job.preset_override or config.get("preset", 1)
    if job.force_audio and not get_preset(preset_id)["extract_audio"]:
        preset_id = 7
    elif job.force_video:
        preset_id = 1

    preset = get_preset(preset_id)
    preset_name = preset["name"]
    return preset_id, preset, preset_name


def _build_output_template(
    job: DownloadJob,
    config: Dict[str, Any],
    download_dir: Path,
) -> Any:
    """Resolve the output template (str or dict) for a job."""
    if job.custom_output_template:
        return job.custom_output_template
    # Clips have separate names and cannot reuse a full download or another range.
    clip = ""
    if job.download_section:
        label = sanitize_filename(job.download_section.replace(":", ".")).replace("%", "%%")
        clip = f" [clip {label}]"
    if _is_generic_stream_url(job.url, job.referer):
        url_hash = hashlib.sha256(job.url.encode("utf-8")).hexdigest()[:8]
        res_tag = extract_resolution_tag(job.url)
        if job.display_title:
            clean_name = sanitize_filename(job.display_title)
            if res_tag and res_tag.lower() not in clean_name.lower():
                stem = f"{clean_name} [{res_tag}]"
            else:
                stem = clean_name
            stem = stem.replace("%", "%%") + clip
            # Square brackets are literal characters in media titles, not globs.
            disk_stem = stem.replace("%%", "%")
            if download_dir.exists() and any(p.stem == disk_stem for p in download_dir.iterdir()):
                stem = f"{stem} [{url_hash}]"
            return {
                "default": str(download_dir / f"{stem}.%(ext)s"),
                "playlist": str(download_dir / "%(playlist_title,playlist)s" / f"%(playlist_index)s - {stem}.%(ext)s"),
            }
        return {
            "default": str(download_dir / f"%(title)s [{url_hash}]{clip}.%(ext)s"),
            "playlist": str(download_dir / "%(playlist_title,playlist)s" / f"%(playlist_index)s - %(title)s [{url_hash}]{clip}.%(ext)s"),
        }
    return {
        "default": str(download_dir / f"%(title)s [%(id)s]{clip}.%(ext)s"),
        "playlist": str(download_dir / "%(playlist_title,playlist)s" / f"%(playlist_index)s - %(title)s [%(id)s]{clip}.%(ext)s"),
    }


def _build_http_headers(job: DownloadJob, config: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Build HTTP headers dict from job referer, matching Origin, UA, and custom headers."""
    headers: Dict[str, str] = {}
    referer = job.referer
    if not referer:
        default_ref = (config or {}).get("default_stream_referer", "https://movy.sx/")
        referer = auto_detect_referer(job.url, default_referer=default_ref)
        if referer:
            job.referer = referer
    if referer:
        clean_ref = str(referer).replace("\r", "").replace("\n", "").strip()
        if clean_ref:
            headers["Referer"] = clean_ref
            parsed_ref = urllib.parse.urlparse(clean_ref)
            if parsed_ref.scheme and parsed_ref.netloc:
                headers.setdefault("Origin", f"{parsed_ref.scheme}://{parsed_ref.netloc}")
    if job.headers:
        for h in job.headers:
            if ":" in h:
                k, v = h.split(":", 1)
                clean_k = k.replace("\r", "").replace("\n", "").strip()
                clean_v = v.replace("\r", "").replace("\n", "").strip()
                if clean_k:
                    headers[clean_k] = clean_v
    if (
        job.url
        and job.url.startswith(("http://", "https://"))
        and not is_mainstream_platform(job.url)
    ):
        has_ua = any(k.lower() == "user-agent" for k in headers)
        if not has_ua:
            headers["User-Agent"] = CHROME_DESKTOP_UA
        has_lang = any(k.lower() == "accept-language" for k in headers)
        if not has_lang:
            headers["Accept-Language"] = "en-US,en;q=0.9"
    return headers


def build_ytdlp_403_impersonate_cmd(
    cmd: List[str],
    url: str,
    target: str = "chrome",
    drop_aria2: bool = True,
) -> Optional[List[str]]:
    """Rebuild a `yt-dlp` command to bypass HTTP 403 via TLS browser impersonation."""
    has_python_cffi = importlib.util.find_spec("curl_cffi") is not None
    use_exe = (not has_python_cffi) and YTDLP_EXE.exists()
    if not has_python_cffi and not use_exe:
        return None

    src = list(cmd)
    if use_exe:
        if len(src) >= 3 and src[1] == "-m" and src[2] == "yt_dlp":
            src = [str(YTDLP_EXE)] + src[3:]
        elif src and Path(src[0]).name.lower() != "yt-dlp.exe":
            src[0] = str(YTDLP_EXE)

    # Filter conflicting/rate-limiting args during impersonate recovery
    filtered: List[str] = []
    i = 0
    while i < len(src):
        tok = src[i]
        if drop_aria2 and tok in ("--downloader", "--downloader-args") and i + 1 < len(src):
            val = src[i + 1].lower()
            if "aria2c" in val or "m3u8:native" in val:
                i += 2
                continue
        if tok == "--impersonate" and i + 1 < len(src):
            i += 2
            continue
        if tok == "--add-header" and i + 1 < len(src):
            hdr_low = src[i + 1].lower()
            if hdr_low.startswith(("user-agent:", "accept-language:")):
                i += 2
                continue
        filtered.append(tok)
        i += 1

    insert_at = filtered.index("--") if "--" in filtered else len(filtered)
    extra_flags: List[str] = ["--impersonate", target]
    if "--no-update" not in filtered:
        extra_flags.append("--no-update")
    if drop_aria2 and "--sleep-requests" not in filtered:
        extra_flags.extend(["--sleep-requests", "1"])

    joined = " ".join(filtered).lower()
    if url.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme and parsed.netloc:
            if "referer:" not in joined and "--referer" not in filtered:
                extra_flags.extend(["--add-header", f"Referer:{parsed.scheme}://{parsed.netloc}/"])
            if "origin:" not in joined:
                extra_flags.extend(["--add-header", f"Origin:{parsed.scheme}://{parsed.netloc}"])

    return filtered[:insert_at] + extra_flags + filtered[insert_at:]


def _build_subtitles_options(
    job: DownloadJob,
    config: Dict[str, Any],
    preset: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Build subtitle-related options if subtitles are enabled and not audio-only."""
    subs_mode = config.get("subtitles_mode", "off")
    if (subs_mode == "off" and not job.force_subs and not job.sub_lang) or preset.get("extract_audio"):
        return None
    lang = job.sub_lang if job.sub_lang else ("en.*" if subs_mode == "en" else "all")
    return {
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [lang],
        "embed_subs": True,
    }


def _build_common_options(
    job: DownloadJob,
    config: Dict[str, Any],
    archive_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Build the complete set of resolved download options shared by both
    native and subprocess backends. Returns a dict mirroring yt-dlp native
    opts keys plus extra metadata keys used by the subprocess renderer.
    """
    _preset_id, preset, preset_name = _resolve_preset(job, config)
    download_dir = Path(job.target_dir or config.get("download_dir", DEFAULT_DOWNLOAD_DIR))
    download_dir.mkdir(parents=True, exist_ok=True)

    # Resolve referer & HTTP headers first so _is_generic_stream_url sees job.referer
    http_headers = _build_http_headers(job, config)

    # Auto-detect movie/show title for generic streams if not already provided
    if not job.display_title and _is_generic_stream_url(job.url, job.referer):
        detected_title = detect_stream_title(job.url)
        if detected_title:
            job.display_title = detected_title

    wants_thumbnail = "--embed-thumbnail" in preset.get("extra_args", [])
    opts: Dict[str, Any] = {
        "outtmpl": _build_output_template(job, config, download_dir),
        "windowsfilenames": True,
        "updatetime": False,
        "nopart": False,
        "continuedl": False,
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": parallel_fragments(config),
        "buffersize": 16 * 1024 * 1024,
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 20,
        "fragment_retries": 25,
        "file_access_retries": 25,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "writethumbnail": wants_thumbnail,
        "postprocessors": [],
        "_preset_name": preset_name,
        "_preset": preset,
    }

    resume = config.get("_resume")
    if resume and resume[0] == job.url and not job.custom_output_template:
        _, staging, etag = resume
        opts["paths"] = {"home": str(download_dir.absolute()), "temp": staging}
        opts["outtmpl"] = _build_output_template(job, config, Path("."))
        opts["continuedl"] = True
        opts.setdefault("http_headers", {}).update({"If-Match": etag, "If-Range": etag})

    # FFmpeg location
    if FFMPEG_EXE.exists():
        opts["ffmpeg_location"] = str(FFMPEG_EXE.parent)

    # Download archive integration (skip for generic/cloud streams whose IDs like 'index-s2160p-v1-a1' collide)
    if config.get("use_download_archive", True) and archive_path and not job.download_section and not _is_generic_stream_url(job.url, job.referer):
        opts["download_archive"] = str(archive_path)

    # Codec format sort preference
    codec_pref = config.get("codec_preference", "auto")
    fmt_sort = resolve_format_sort(codec_pref)
    if fmt_sort:
        opts["format_sort"] = fmt_sort.split(",")

    # Custom format override
    if job.custom_format_str:
        opts["format"] = job.custom_format_str
        opts["merge_output_format"] = "mp4"
        opts["_preset_name"] = f"Custom: {job.custom_format_str}"
    else:
        if preset["extract_audio"]:
            opts["format"] = preset["format"]
            opts["postprocessors"].append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": preset["audio_format"],
                "preferredquality": "0" if preset["audio_format"] == "mp3" else None,
            })
            opts["postprocessors"].append({"key": "FFmpegMetadata", "add_metadata": True})
            if wants_thumbnail:
                opts["postprocessors"].append({"key": "EmbedThumbnail"})
            if config.get("audio_loudness_norm", False):
                opts.setdefault("postprocessor_args", {})
                opts["postprocessor_args"]["ExtractAudio"] = ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
        else:
            raw_fmt = preset["format"]
            if config.get("prefer_no_watermark", True):
                raw_fmt = _inject_no_watermark_filter(raw_fmt)
            opts["format"] = raw_fmt
            if preset["merge_format"]:
                opts["merge_output_format"] = preset["merge_format"]
            opts["postprocessors"].append({"key": "FFmpegMetadata", "add_metadata": True})
            if wants_thumbnail:
                opts["postprocessors"].append({"key": "EmbedThumbnail"})
        if preset.get("extra_args"):
            opts["_extra_args"] = list(preset["extra_args"])

    # No-watermark extractor configuration for social platforms
    if config.get("prefer_no_watermark", True):
        opts["extractor_args"] = {
            "tiktok": {
                "api_hostname": ["api16-normal-c-useast1a.tiktokv.com"],
                "app_info": ["musical_ly"],
            },
            "douyin": {
                "app_info": ["aweme"],
            }
        }

    # Browser cookies
    cookies = config.get("browser_cookies", "none")
    if cookies and cookies != "none":
        opts["cookiesfrombrowser"] = (cookies, None, None, None)

    # Netscape cookies.txt file
    cookie_file = config.get("cookies_file", "none")
    if cookie_file and cookie_file != "none" and Path(cookie_file).exists():
        opts["cookiefile"] = str(Path(cookie_file).resolve())

    # Speed limit
    limit = speed_limit(config)
    if limit:
        try:
            m = 1024 * 1024 if "m" in limit.lower() else (1024 if "k" in limit.lower() else 1)
            num = float("".join([c for c in limit if c.isdigit() or c == "."]))
            opts["ratelimit"] = int(num * m)
        except Exception:
            pass

    # Referer & HTTP Headers (resolved at start of _build_common_options)
    if http_headers:
        opts.setdefault("http_headers", {}).update(http_headers)

    # Subtitles handling
    subs_opts = _build_subtitles_options(job, config, preset)
    if subs_opts:
        opts.update(subs_opts)
        opts["postprocessors"].append({"key": "FFmpegEmbedSubtitle"})

    # SponsorBlock
    if config.get("sponsorblock", False):
        opts["postprocessors"].append({
            "key": "SponsorBlock",
            "categories": ["sponsor", "selfpromo"],
        })
        opts["postprocessors"].append({
            "key": "ModifyChapters",
            "remove_sponsor_segments": ["sponsor", "selfpromo"],
        })

    # Playlist selective items
    if job.playlist_items:
        opts["playlist_items"] = job.playlist_items
        opts["noplaylist"] = False
    elif not job.force_playlist:
        if "playlist?list=" not in job.url:
            opts["noplaylist"] = True

    # Extra metadata tags
    if job.extra_metadata:
        opts["postprocessors"].append({
            "key": "FFmpegMetadata",
            "add_metadata": True,
        })

    # Download section (clip/trim)
    if job.download_section:
        opts["force_keyframes_at_cuts"] = True

    return opts


def build_native_ytdlp_opts(
    job: DownloadJob,
    config: Dict[str, Any],
    archive_path: Optional[Path] = None,
) -> Tuple[Dict[str, Any], str]:
    """
    Construct native Python parameter dictionary for yt_dlp.YoutubeDL.
    """
    opts = _build_common_options(job, config, archive_path=archive_path)
    preset_name = opts.pop("_preset_name", "Unknown")
    opts.pop("_preset", None)
    opts.pop("_extra_args", None)
    opts["retry_sleep_functions"] = {
        "http": lambda retry: min(20, 2 ** (retry - 1)),
        "fragment": lambda retry: min(20, 2 ** (retry - 1)),
        "file_access": lambda retry: min(10, 2 ** (retry - 1)),
    }
    if job.download_section:
        from yt_dlp.utils import download_range_func, parse_duration

        start, _, end = job.download_section.partition("-")
        begin = parse_duration(start)
        finish = float("inf") if end.lower() in ("inf", "infinite") else parse_duration(end)
        if begin is None or finish is None or begin < 0 or finish <= begin:
            raise ValueError("Expected a clip range such as 01:00-02:00")
        opts["download_ranges"] = download_range_func([], [(begin, finish)])

    return opts, preset_name


def build_subprocess_command(
    job: DownloadJob,
    config: Dict[str, Any],
    archive_path: Optional[Path] = None,
) -> Tuple[List[str], str]:
    """
    Construct CLI command arguments for yt-dlp.exe fallback / aria2c multi-stream.
    """
    opts = _build_common_options(job, config, archive_path=archive_path)
    preset_name = opts.pop("_preset_name", "Unknown")
    preset = opts.pop("_preset", {})
    extra_args = opts.pop("_extra_args", [])

    cmd: List[str] = [
        *get_ytdlp_cli_prefix(),
        "--windows-filenames",
        "--no-mtime",
        "--part",
        "--continue" if opts["continuedl"] else "--no-continue",
        "--abort-on-unavailable-fragments",
        "--print", "after_move:WORKSTATION_OUTPUT|%(filepath)j",
        "--no-simulate",
        "--no-quiet",
        "-N", str(opts["concurrent_fragment_downloads"]),
        "--buffer-size", "16M",
        "--http-chunk-size", "10M",
        "--retries", "20",
        "--fragment-retries", "25",
        "--file-access-retries", "25",
        "--retry-sleep", "http:exp=1:20",
        "--retry-sleep", "fragment:exp=1:20",
        "--retry-sleep", "file_access:exp=1:10",
        "--fixup", "warn",
        "--progress",
        "--newline",
        "--progress-template",
        "download:PROGRESS|P=%(progress._percent_str)s|D=%(progress._downloaded_bytes_str)s|T=%(progress._total_bytes_str,progress._total_bytes_estimate_str)s|S=%(progress._speed_str)s|E=%(progress._eta_str)s|F=%(progress.fragment_index)s/%(progress.fragment_count)s",
    ]

    if FFMPEG_EXE.exists():
        cmd.extend(["--ffmpeg-location", str(FFMPEG_EXE.parent)])

    for kind, folder in opts.get("paths", {}).items():
        cmd.extend(["--paths", f"{kind}:{folder}"])

    if ARIA2C_EXE.exists() and not job.download_section and not opts["continuedl"]:
        cmd.extend([
            "--downloader", "aria2c",
            "--downloader", "dash,m3u8:native",
            "--downloader-args", "aria2c:-s 16 -x 16 -k 1M -j 16 --summary-interval=1 --console-log-level=warn",
        ])

    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])

    if opts.get("download_archive"):
        cmd.extend(["--download-archive", str(opts["download_archive"])])

    if opts.get("format_sort"):
        cmd.extend(["--format-sort", ",".join(opts["format_sort"])])

    if config.get("prefer_no_watermark", True):
        cmd.extend([
            "--extractor-args", "tiktok:api_hostname=api16-normal-c-useast1a.tiktokv.com;app_info=musical_ly",
            "--extractor-args", "douyin:app_info=aweme",
        ])

    if opts.get("cookiesfrombrowser"):
        cmd.extend(["--cookies-from-browser", str(opts["cookiesfrombrowser"][0])])

    if opts.get("cookiefile"):
        cmd.extend(["--cookies", opts["cookiefile"]])

    if opts.get("ratelimit") is not None:
        # Native backend stores bytes; subprocess backend accepts human-readable (e.g. "5M")
        raw_limit = speed_limit(config)
        if raw_limit:
            cmd.extend(["--limit-rate", raw_limit])

    if opts.get("http_headers"):
        for k, v in opts["http_headers"].items():
            cmd.extend(["--add-header", f"{k}:{v}"])

    out_tmpl = opts["outtmpl"]
    if isinstance(out_tmpl, dict):
        cmd.extend(["-o", f"playlist:{out_tmpl['playlist']}", "-o", out_tmpl["default"]])
    else:
        cmd.extend(["-o", str(out_tmpl)])

    if job.download_section:
        cmd.extend(["--download-sections", f"*{job.download_section}", "--force-keyframes-at-cuts"])

    if job.playlist_items:
        cmd.extend(["--playlist-items", job.playlist_items, "--yes-playlist"])
    elif not job.force_playlist:
        if "playlist?list=" not in job.url:
            cmd.append("--no-playlist")
    else:
        cmd.append("--yes-playlist")

    if job.custom_format_str:
        cmd.extend(["-f", job.custom_format_str])
        cmd.extend(["--merge-output-format", "mp4", "--embed-thumbnail", "--embed-metadata"])
    else:
        if preset.get("extract_audio"):
            cmd.extend(["-f", opts["format"], "-x", "--audio-format", preset.get("audio_format", "mp3")])
            if config.get("audio_loudness_norm", False):
                cmd.extend(["--postprocessor-args", "ExtractAudio:-af loudnorm=I=-16:TP=-1.5:LRA=11"])
        else:
            fmt_str = opts.get("format", preset.get("format"))
            if fmt_str:
                cmd.extend(["-f", fmt_str])
            if preset.get("merge_format"):
                cmd.extend(["--merge-output-format", preset["merge_format"]])
        if extra_args:
            cmd.extend(extra_args)

    if opts.get("writesubtitles"):
        lang = opts.get("subtitleslangs", ["all"])[0]
        cmd.extend(["--write-auto-subs", "--write-subs", "--sub-langs", lang])
        if "--embed-subs" not in extra_args:
            cmd.append("--embed-subs")

    if config.get("sponsorblock", False):
        cmd.extend(["--sponsorblock-remove", "sponsor,selfpromo"])

    cmd.extend(["--", job.url])
    return cmd, preset_name
