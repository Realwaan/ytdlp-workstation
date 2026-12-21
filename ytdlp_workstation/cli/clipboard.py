"""
Clipboard watcher thread.

Monitors the system clipboard for media URLs and Spotify links, auto-enqueuing
downloads when clipboard mode is set to "auto". Extracted from cli/main.py.
"""

__all__ = ["clipboard_watcher_thread"]

import time
import threading
import urllib.parse
from typing import Optional

from ..core.state import STATE, DownloadJob, AppState, resolve_state
from ..core.config import DEFAULT_DOWNLOAD_DIR
from ..queue.manager import QueueManager
from ..extractors.url_detector import is_valid_media_url, extract_media_url, clean_url
from ..extractors.referer import (
    auto_detect_referer,
    is_mainstream_platform,
    is_valid_streaming_referer,
    KNOWN_STREAMING_DOMAINS,
    CDN_TO_REFERER_MAP,
    MAINSTREAM_PLATFORMS,
)
from ..extractors.title_detector import detect_stream_title
from ..extractors.spotify import is_spotify_url
from ..extractors.no_watermark import resolve_no_watermark_media
from ..utils.clipboard import get_clipboard_text
from ..utils.notifications import play_sound
from . import inbox
from .console import CONSOLE
from .input_reader import prompt_video_quality, read_single_choice
from .command_dispatcher import enqueue_spotify_download
from .ui import enqueue_with_feedback, Fore, Style


def _resolve_state(state: Optional[AppState] = None) -> AppState:
    return resolve_state(state)


def _prompt_and_enqueue(url: str, auto_ref: Optional[str], queue_mgr: QueueManager, state: AppState, detected_title: Optional[str] = None) -> None:
    job = DownloadJob(
        url=url,
        referer=auto_ref,
        display_title=detected_title,
        needs_quality_prompt=True,
    )
    chosen_preset, custom_fmt = prompt_video_quality(url, referer=auto_ref, state=state, job=job)
    if chosen_preset is not None or custom_fmt is not None:
        job.preset_override = chosen_preset
        job.custom_format_str = custom_fmt
        if not enqueue_with_feedback(queue_mgr, job):
            return
        title_note = f"{Fore.LIGHTGREEN_EX}{job.display_title}{Style.RESET_ALL} — " if job.display_title else ""
        ref_note = f" {Fore.LIGHTBLACK_EX}(referer: {auto_ref}){Style.RESET_ALL}" if auto_ref else ""
        print(f"{Fore.GREEN}[+] Queued{Style.RESET_ALL} {Fore.CYAN}[{job.id}]{Style.RESET_ALL} {title_note}{url}{ref_note}\n")


def _resolve_clipboard_media(url: str, state: AppState):
    """Perform network lookups only in auto mode or after confirmation."""
    explicit_ref: Optional[str] = None
    nowm_title: Optional[str] = None
    if state.config.get("prefer_no_watermark", True):
        try:
            nowm = resolve_no_watermark_media(url)
        except Exception:
            nowm = None
        if nowm and nowm.direct_url:
            url = nowm.direct_url
            explicit_ref = nowm.referer or None
            nowm_title = nowm.title or None
            print(f"\n{Fore.GREEN}[💧] Auto-detected clean unwatermarked stream for {nowm.platform}!{Style.RESET_ALL}")

    auto_ref = explicit_ref or auto_detect_referer(url, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
    if auto_ref:
        print(f"\n{Fore.GREEN}[⚡] Auto-detected Cloud Stream! Attached Referer:{Style.RESET_ALL} {Fore.CYAN}{auto_ref}{Style.RESET_ALL}")

    detected_title = nowm_title
    if not detected_title and (auto_ref or ".m3u8" in url.lower() or "/vd/" in url.lower()):
        detected_title = detect_stream_title(url, last_seen_website=state.last_seen_website)
        if detected_title:
            print(f"{Fore.GREEN}[🎬] Auto-detected Movie Title:{Style.RESET_ALL} {Fore.LIGHTGREEN_EX}{detected_title}{Style.RESET_ALL}")

    return url, auto_ref, detected_title


def _confirm_and_enqueue(
    url: str,
    auto_ref: Optional[str],
    queue_mgr: QueueManager,
    state: AppState,
    detected_title: Optional[str] = None,
    is_spotify: bool = False,
) -> None:
    """Confirm clipboard URL on the main REPL thread before enqueuing."""
    label = f"{detected_title} ({url})" if detected_title else url
    choice = read_single_choice(
        {"y", "n", "s"},
        default_val="n",
        state=state,
        prompt=f"{Fore.CYAN}[?] Download clipboard link? {Fore.WHITE}{label[:65]}{Fore.CYAN} [y/N]: {Style.RESET_ALL}",
    )
    if choice != "y":
        print(f"{Fore.LIGHTBLACK_EX}[!] Skipped clipboard link.{Style.RESET_ALL}\n")
        return
    if is_spotify:
        enqueue_spotify_download(url, queue_mgr, state=state)
        return
    url, auto_ref, detected_title = _resolve_clipboard_media(url, state)
    if state.config.get("ask_quality_each_time", True):
        _prompt_and_enqueue(url, auto_ref, queue_mgr, state, detected_title)
        return
    job = DownloadJob(url=url, referer=auto_ref, display_title=detected_title, needs_quality_prompt=False)
    if not enqueue_with_feedback(queue_mgr, job):
        return
    title_note = f"{Fore.LIGHTGREEN_EX}{job.display_title}{Style.RESET_ALL} — " if job.display_title else ""
    print(f"{Fore.GREEN}[+] Queued{Style.RESET_ALL} {Fore.CYAN}[{job.id}]{Style.RESET_ALL} {title_note}{url}\n")


def clipboard_watcher_thread(queue_mgr: QueueManager, state: Optional[AppState] = None):
    """Background thread that monitors system clipboard."""
    state = _resolve_state(state)
    last_text = ""
    try:
        last_text = get_clipboard_text().strip()
    except Exception:
        pass

    while not state.stop_requested:
        time.sleep(0.4)
        clip_mode = state.config.get("clipboard_mode", "auto")
        if clip_mode == "off":
            continue

        try:
            current_text = get_clipboard_text()
        except Exception:
            continue

        if not current_text or not isinstance(current_text, str):
            continue

        current_text = current_text.strip()
        if current_text == last_text:
            continue

        last_text = current_text
        lower_txt = current_text.lower()

        # Check if copied text is a streaming website URL (never match YouTube/Twitch/CDN/media links)
        matched_site = None
        for s_domain, s_url in KNOWN_STREAMING_DOMAINS.items():
            if s_domain in lower_txt:
                matched_site = s_url
                break
        if (
            not matched_site
            and lower_txt.startswith(("http://", "https://"))
            and not is_mainstream_platform(lower_txt)
            and not any(c in lower_txt for c in CDN_TO_REFERER_MAP)
            and any(k in lower_txt for k in ("movie", "watch", "stream", "series", "anime"))
        ):
            parsed = urllib.parse.urlparse(current_text)
            if parsed.netloc:
                candidate = f"{parsed.scheme}://{parsed.netloc}/"
                if is_valid_streaming_referer(candidate):
                    matched_site = candidate

        if matched_site and not any(ext in lower_txt for ext in (".mp4", ".m3u8", ".webm", ".mkv", ".mpd", ".ts", "/vd/", "/hls/")):
            if state.last_seen_website != matched_site:
                state.last_seen_website = matched_site
                state.set_config("default_stream_referer", matched_site)
                play_sound("notice", enabled=state.config.get("sound_effects", True))
                print(f"\n{Fore.GREEN}[⚡] Auto-detected Active Streaming Site:{Style.RESET_ALL} {Fore.CYAN}{matched_site}{Style.RESET_ALL} {Fore.LIGHTBLACK_EX}(Stream links will auto-use this referer){Style.RESET_ALL}\n")
            continue

        # Check if copied text is Spotify
        if is_spotify_url(current_text):
            m_url = extract_media_url(current_text) or current_text
            clean = clean_url(m_url)
            with state.lock:
                if clean in state.seen_clipboard:
                    continue
                state.seen_clipboard.add(clean)
            play_sound("notice", enabled=state.config.get("sound_effects", True))
            print(f"\n{Fore.GREEN}[⚡] Auto-detected Spotify link on Clipboard!{Style.RESET_ALL} {Fore.CYAN}{m_url}{Style.RESET_ALL}")
            if clip_mode == "auto":
                inbox.post(enqueue_spotify_download, m_url, queue_mgr, state)
            elif clip_mode == "prompt":
                inbox.post(_confirm_and_enqueue, m_url, None, queue_mgr, state, None, True)
            continue

        # Check media URL
        if not is_valid_media_url(current_text, media_filter_only=state.config.get("media_filter_only", True)):
            continue

        url = extract_media_url(current_text) or current_text
        clean = clean_url(url)

        with state.lock:
            if clean in state.seen_clipboard:
                continue
            state.seen_clipboard.add(clean)

        play_sound("notice", enabled=state.config.get("sound_effects", True))
        if clip_mode == "prompt":
            inbox.post(_confirm_and_enqueue, url, None, queue_mgr, state)
            continue
        url, auto_ref, detected_title = _resolve_clipboard_media(url, state)

        if clip_mode == "auto":
            needs_prompt = state.config.get("ask_quality_each_time", True)
            if needs_prompt:
                inbox.post(_prompt_and_enqueue, url, auto_ref, queue_mgr, state, detected_title)
            else:
                job = DownloadJob(url=url, referer=auto_ref, display_title=detected_title, needs_quality_prompt=False)
                if not enqueue_with_feedback(queue_mgr, job):
                    return
                title_note = f"{Fore.LIGHTGREEN_EX}{job.display_title}{Style.RESET_ALL} — " if job.display_title else ""
                print(f"{Fore.GREEN}[+] Queued{Style.RESET_ALL} {Fore.CYAN}[{job.id}]{Style.RESET_ALL} {title_note}{url}\n")
