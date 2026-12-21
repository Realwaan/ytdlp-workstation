"""
Subprocess execution engine for aria2c gigabit turbo and external downloader tasks.
"""

__all__ = ["run_subprocess_download"]

import json
import re
import time
import threading
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from ..core.state import DownloadJob
from ..core.config import DEFAULT_DOWNLOAD_DIR
from ..utils.system import set_console_title, reset_console_title
from .format_builder import build_subprocess_command, build_ytdlp_403_impersonate_cmd
from .media_output import confirm_output, existing_output
from .process_supervisor import SUPERVISOR
from .rust_accel import is_rust_enabled, rust_core
from . import fragment_registry

_ARIA2_RE = re.compile(
    r"\[#[0-9a-fA-F]+\s+([^\s/]+)/([^\s(]+)\((\d+(?:\.\d+)?)%\).*?DL:([^\s\]]+)(?:\s+ETA:([^\s\]]+))?"
)
# Final-output lines printed by yt-dlp after merging / audio extraction / dedupe.
_MERGER_RE = re.compile(r'\[Merger\] Merging formats into "(.+)"')
_EXTRACT_RE = re.compile(r"\[ExtractAudio\] Destination: (.+)")
_ALREADY_RE = re.compile(r"\[download\] (.+) has already been downloaded")

_THUMBNAIL_ERR_MARKERS = (
    "unable to embed using ffprobe & ffmpeg",
    "unable to embed thumbnails using atomicparsley",
    "unable to embed using mutagen",
    "supported filetypes for thumbnail embedding",
    "ffmpegthumbnailsconvertor",
    "embedthumbnail",
)


def _is_nonfatal_thumbnail_error(errors: List[str]) -> bool:
    """Return True when every recorded error originates solely from thumbnail embedding."""
    non_empty = [str(err).strip().lower() for err in errors if str(err).strip()]
    if not non_empty:
        return False
    return all(any(marker in err for marker in _THUMBNAIL_ERR_MARKERS) for err in non_empty)


def _set_output(job: DownloadJob, path_str: str) -> None:
    path_str = path_str.strip().strip('"')
    if path_str:
        job.output_path = path_str
        job.saved_filename = Path(path_str).name


def _has_http_403_error(errors: List[str]) -> bool:
    """Return True if captured output indicates an HTTP 403 anti-bot / WAF block."""
    for err in errors:
        low = str(err).lower()
        if "http error 403" in low or "403: forbidden" in low or "status=403" in low:
            return True
    return False


def _run_subprocess_once(
    job: DownloadJob,
    cmd: List[str],
    config: dict,
    effective_target: str,
    on_progress: Optional[Callable[[DownloadJob], None]] = None,
) -> Tuple[bool, List[str]]:
    """Run one yt-dlp subprocess invocation and parse telemetry/errors."""
    captured_errors: List[str] = []
    # Native fallback and retries reuse the same job. Do not inherit stale evidence.
    job.output_path = job.saved_filename = job.error_message = ""
    job.was_archive_skipped = False
    job.final_outputs.clear()
    final_path = None
    stall_timeout = float(config.get("stall_timeout", 300) or 0)
    watchdog_stop = threading.Event()

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1
        )
        SUPERVISOR.register(job.id, proc)

        last_activity = time.time()

        def _stall_watchdog():
            """Kill the process tree when it produces no output for stall_timeout seconds."""
            while not watchdog_stop.is_set():
                watchdog_stop.wait(1.0)
                if watchdog_stop.is_set():
                    return
                if proc.poll() is not None:
                    return
                if stall_timeout > 0 and (time.time() - last_activity) > stall_timeout:
                    captured_errors.append(
                        f"No output for {int(stall_timeout)}s - process stalled and was killed"
                    )
                    SUPERVISOR.kill_job_process(job.id)
                    return

        watchdog_t = threading.Thread(target=_stall_watchdog, name=f"Watchdog-{job.id}", daemon=True)
        watchdog_t.start()

        for raw_line in proc.stdout:
            last_activity = time.time()
            if job.is_cancelled.is_set():
                SUPERVISOR.kill_job_process(job.id)
                job.status = "CANCELLED"
                return False, captured_errors

            line = raw_line.strip()
            if not line:
                continue

            if line.startswith("WORKSTATION_OUTPUT|"):
                try:
                    value = json.loads(line.partition("|")[2])
                except ValueError:
                    continue
                if isinstance(value, str) and value:
                    final_path = value
                    job.final_outputs.append(value)
                continue

            if is_rust_enabled() and rust_core is not None and hasattr(rust_core, "parse_progress_line"):
                ev = rust_core.parse_progress_line(line)
                if ev is not None:
                    kind, pct, dl_s, tot_s, spd_s, eta_s, extra = ev
                    if kind == "progress":
                        job.status = "PROCESSING" if pct >= 100.0 else "DOWNLOADING"
                        job.progress_pct = pct
                        job.downloaded_str = dl_s
                        job.total_str = tot_s
                        job.speed_str = spd_s
                        job.eta_str = eta_s
                        job.fragment_str = extra
                        set_console_title(
                            f"[{job.progress_pct:.1f}% - {job.speed_str} - ETA {job.eta_str}] YT-DLP Workstation"
                        )
                        if on_progress:
                            on_progress(job)
                    elif kind == "aria2c":
                        job.status = "DOWNLOADING"
                        job.downloaded_str = dl_s
                        job.total_str = tot_s
                        job.progress_pct = pct
                        job.speed_str = spd_s
                        job.eta_str = eta_s
                        set_console_title(
                            f"[{job.progress_pct:.1f}% - {job.speed_str} - ETA {job.eta_str}] YT-DLP Workstation"
                        )
                        if on_progress:
                            on_progress(job)
                    elif kind == "postprocess":
                        job.status = "PROCESSING"
                        job.progress_pct = 100.0
                        if extra:
                            _set_output(job, extra)
                        if on_progress:
                            on_progress(job)
                    elif kind == "destination":
                        if extra:
                            fragment_registry.claim(job.id, extra)
                            _set_output(job, extra)
                    elif kind == "archive_skip":
                        job.was_archive_skipped = True
                        if extra:
                            _set_output(job, extra)
                    elif kind == "error":
                        if extra:
                            captured_errors.append(extra)
                continue

            if "PROGRESS|P=" in line or ("P=" in line and "|D=" in line and "|S=" in line):
                parts = line.split("PROGRESS|")[-1].split("|")
                p_map = {}
                for seg in parts:
                    if "=" in seg:
                        k, v = seg.split("=", 1)
                        p_map[k.strip()] = v.strip()

                try:
                    pct_val = float(p_map.get("P", "0.0").replace("%", "").strip())
                except Exception:
                    pct_val = 0.0

                job.status = "DOWNLOADING"
                job.progress_pct = pct_val
                job.downloaded_str = p_map.get("D", "")
                job.total_str = p_map.get("T", "")
                job.speed_str = p_map.get("S", "--")
                job.eta_str = p_map.get("E", "--:--")
                job.fragment_str = p_map.get("F", "")

                if pct_val >= 100.0 and job.status != "PROCESSING":
                    job.status = "PROCESSING"

                set_console_title(f"[{job.progress_pct:.1f}% - {job.speed_str} - ETA {job.eta_str}] YT-DLP Workstation")

                if on_progress:
                    on_progress(job)

            elif "[#" in line and "%" in line and "DL:" in line:
                m = _ARIA2_RE.search(line)
                if m:
                    job.status = "DOWNLOADING"
                    job.downloaded_str = m.group(1)
                    job.total_str = m.group(2)
                    try:
                        job.progress_pct = float(m.group(3))
                    except Exception:
                        pass
                    job.speed_str = f"{m.group(4)}/s"
                    job.eta_str = m.group(5) or "--:--"
                    set_console_title(f"[{job.progress_pct:.1f}% - {job.speed_str} - ETA {job.eta_str}] YT-DLP Workstation")
                    if on_progress:
                        on_progress(job)

            elif "[Merger]" in line or "[ExtractAudio]" in line:
                job.status = "PROCESSING"
                job.progress_pct = 100.0
                m = _MERGER_RE.search(line) or _EXTRACT_RE.search(line)
                if m:
                    _set_output(job, m.group(1))
                if on_progress:
                    on_progress(job)

            elif "[download] Destination:" in line:
                try:
                    dest = line.split("Destination:", 1)[1].strip()
                    fragment_registry.claim(job.id, dest)
                    _set_output(job, dest)
                except Exception:
                    pass

            elif "has already been downloaded" in line or "has already been recorded in the archive" in line:
                job.was_archive_skipped = True
                m = _ALREADY_RE.search(line)
                if m:
                    _set_output(job, m.group(1))

            elif "ERROR:" in line:
                err_detail = line.replace("ERROR:", "").strip()
                if err_detail:
                    captured_errors.append(err_detail)

        proc.wait()
        watchdog_stop.set()

        if job.is_cancelled.is_set():
            job.status = "CANCELLED"
            return False, captured_errors

        if final_path:
            _set_output(job, final_path)
        success = proc.returncode == 0
        if success and not confirm_output(job, effective_target):
            return False, [job.error_message]

        if not success and _is_nonfatal_thumbnail_error(captured_errors):
            out_file = existing_output(job, effective_target)
            if out_file is not None:
                # Leave artwork and temporary files of unknown ownership alone.
                job.was_archive_skipped = False
                _set_output(job, str(out_file))
                success = True

        return success, captured_errors
    finally:
        watchdog_stop.set()
        SUPERVISOR.unregister(job.id)


def run_subprocess_download(
    job: DownloadJob,
    config: dict,
    archive_path: Optional[Path] = None,
    on_progress: Optional[Callable[[DownloadJob], None]] = None
) -> bool:
    """Execute download using external yt-dlp CLI process (with 403 TLS-impersonation & sniffer recovery)."""
    cmd, preset_name = build_subprocess_command(job, config, archive_path=archive_path)
    effective_target = job.target_dir or config.get("download_dir", DEFAULT_DOWNLOAD_DIR)

    job.start_time = time.time()
    job.status = "DOWNLOADING"

    try:
        success, captured_errors = _run_subprocess_once(
            job, cmd, config, effective_target, on_progress=on_progress
        )

        # Automatic anti-bot HTTP 403 recovery:
        # 1) Retry via TLS browser impersonation ladder (`chrome`, `edge`, `firefox`)
        #    using `yt-dlp.exe` / `curl_cffi` without aria2c rate-limit flooding.
        # 2) On webpage URLs, fall back to Rust HTTP/2 media sniffer if impersonation still hits 403.
        if not success and not job.is_cancelled.is_set() and _has_http_403_error(captured_errors):
            profiles = ("chrome", "edge", "firefox")
            for idx, target_profile in enumerate(profiles):
                if job.is_cancelled.is_set():
                    break
                if idx > 0:
                    time.sleep(0.8)
                    if job.is_cancelled.is_set():
                        break
                retry_cmd = build_ytdlp_403_impersonate_cmd(
                    cmd, job.url, target=target_profile, drop_aria2=True
                )
                if not retry_cmd:
                    break
                success, retry_errors = _run_subprocess_once(
                    job, retry_cmd, config, effective_target, on_progress=on_progress
                )
                if retry_errors:
                    captured_errors = retry_errors
                if success or not _has_http_403_error(captured_errors):
                    break

            if (
                not success
                and not job.is_cancelled.is_set()
                and job.url.startswith(("http://", "https://"))
                and not job.url.split("?", 1)[0].lower().endswith((".mp4", ".m3u8", ".mpd", ".ts", ".webm"))
            ):
                try:
                    from ..extractors.web_sniffer import sniff_webpage_media
                    sniffed = sniff_webpage_media(job.url, timeout=10.0)
                    if sniffed and sniffed.media_url and sniffed.media_url != job.url:
                        orig_url, orig_ref, orig_title = job.url, job.referer, job.display_title
                        job.url = sniffed.media_url
                        job.referer = sniffed.referer or orig_url
                        if not job.display_title and sniffed.title:
                            job.display_title = sniffed.title
                        try:
                            sniff_cmd, _ = build_subprocess_command(job, config, archive_path=archive_path)
                            imp_sniff = build_ytdlp_403_impersonate_cmd(
                                sniff_cmd, job.url, target="chrome", drop_aria2=True
                            )
                            success, sniff_errors = _run_subprocess_once(
                                job, imp_sniff or sniff_cmd, config, effective_target, on_progress=on_progress
                            )
                            if sniff_errors and not success:
                                captured_errors = sniff_errors
                        finally:
                            job.url = orig_url
                            job.referer = orig_ref
                            if orig_title:
                                job.display_title = orig_title
                except Exception:
                    pass

        if job.is_cancelled.is_set():
            job.status = "CANCELLED"
            return False

        if success:
            job.status = "COMPLETED"
            job.progress_pct = 100.0
            if on_progress:
                on_progress(job)
        else:
            job.status = "FAILED"
            job.error_message = " | ".join(captured_errors[:2]) if captured_errors else "Process exited with non-zero code"

        return success

    except Exception as e:
        job.status = "FAILED"
        job.error_message = str(e)
        return False
    finally:
        job.finish_time = time.time()
        fragment_registry.release(job.id)
        reset_console_title()
