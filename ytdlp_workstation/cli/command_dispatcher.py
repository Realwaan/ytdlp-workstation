"""
CLI command dispatcher.

Handles parsing and execution of user-entered commands at the terminal prompt.
Extracted from cli/main.py to reduce the god-module surface and make each
command group independently testable.
"""

__all__ = [
    "handle_user_command",
    "select_preset_menu",
    "toggle_settings_menu",
]

import os
import sys
import subprocess
import urllib.parse
from pathlib import Path
from typing import Optional

from ..core.state import STATE, DownloadJob, AppState, resolve_state
from ..core.config import DEFAULT_DOWNLOAD_DIR, YTDLP_EXE, get_ytdlp_cli_prefix, parallel_fragments, speed_limit
from ..core.presets import PRESETS, QUALITY_SHORTCUT_MAP
from ..queue.manager import QueueManager
from ..extractors.url_detector import is_valid_media_url, extract_media_url, GENERIC_URL_REGEX, clean_url
from ..extractors.referer import auto_detect_referer, KNOWN_STREAMING_DOMAINS
from ..extractors.title_detector import detect_stream_title
from ..extractors.spotify import is_spotify_url
from ..engine.fragment_merger import find_fragment_groups, merge_all_pending_fragments
from ..engine.rust_accel import HAS_RUST_CORE, is_rust_enabled, set_rust_enabled
from ..utils.system import sanitize_filename, open_file_or_folder
from .console import CONSOLE
from .ui import enqueue_with_feedback, Fore, Style, print_banner, print_help, format_job_progress, format_linux_bar
from .input_reader import prompt_video_quality, inspect_and_pick_formats, ask_text
from .commands import (
    cmd_play,
    cmd_search,
    cmd_inspect,
    cmd_queue_status,
    cmd_archive_management,
    cmd_codec,
    cmd_reveal,
    cmd_retry,
    cmd_nowm,
    cmd_sniff,
    cmd_clean,
    cmd_sub,
    cmd_webhook,
    cmd_batch,
    cmd_norm,
    cmd_lyrics,
    cmd_dashboard,
    cmd_rank,
    cmd_rust,
    enqueue_spotify_download,
    enqueue_media_url,
    handle_preset_shortcut,
)


def _resolve_state(state: Optional[AppState] = None) -> AppState:
    return resolve_state(state)


def select_preset_menu(state: Optional[AppState] = None):
    """Interactive preset selection menu."""
    state = _resolve_state(state)
    print(f"\n{Fore.CYAN}═══ SELECT DEFAULT QUALITY PRESET ═══{Style.RESET_ALL}")
    for pid, p in PRESETS.items():
        is_cur = " [ACTIVE]" if pid == state.config.get("preset", 1) else ""
        color = Fore.LIGHTGREEN_EX if is_cur else Fore.WHITE
        print(f"  {color}[{pid}] {p['name']}{is_cur}{Style.RESET_ALL}")
        print(f"      {Fore.LIGHTBLACK_EX}{p['desc']}{Style.RESET_ALL}")

    print(f"\n  {Fore.YELLOW}[0] Toggle 'Ask Quality on Each Download'{Style.RESET_ALL} (Currently: {'ON' if state.config.get('ask_quality_each_time', True) else 'OFF'})")
    choice = ask_text(f"\n{Fore.CYAN}Enter option (1-12, or 0 to toggle): {Style.RESET_ALL}", state).lower()
    if choice == "0":
        state.set_config("ask_quality_each_time", not state.config.get("ask_quality_each_time", True))
        print(f"{Fore.GREEN}[✓] 'Ask Quality on Each Download' updated.{Style.RESET_ALL}\n")
    elif choice in [str(i) for i in PRESETS.keys()]:
        state.set_config("preset", int(choice))
        print(f"{Fore.GREEN}[✓] Default preset set to #{choice}: {PRESETS[int(choice)]['name']}{Style.RESET_ALL}\n")


def toggle_settings_menu(state: Optional[AppState] = None, queue_mgr: Optional[QueueManager] = None):
    """Full settings configuration menu."""
    state = _resolve_state(state)
    print(f"\n{Fore.CYAN}═══ WORKSTATION SETTINGS ═══{Style.RESET_ALL}")
    print(f"  [1] Ask Quality on Each Download              : {'ON' if state.config.get('ask_quality_each_time', True) else 'OFF'}")
    print(f"  [2] Browser Cookies                           : {state.config.get('browser_cookies', 'none').upper()}")
    print(f"  [3] Subtitles Mode                            : {state.config.get('subtitles_mode', 'off').upper()}")
    print(f"  [4] Speed Limit                               : {speed_limit(state.config) or 'Unlimited'}")
    print(f"  [5] Desktop Notifications                     : {'ON' if state.config.get('desktop_notifications', True) else 'OFF'}")
    print(f"  [6] Sound Effects (Chimes)                    : {'ON' if state.config.get('sound_effects', True) else 'OFF'}")
    print(f"  [7] SponsorBlock                              : {'ON' if state.config.get('sponsorblock', False) else 'OFF'}")
    print(f"  [8] Download Archive (Duplicate Blocker)      : {'ON' if state.config.get('use_download_archive', True) else 'OFF'}")
    print(f"  [9] Max Parallel Concurrent Workers           : {state.config.get('max_concurrent_downloads', 2)}")
    print(f"  [a] Codec Preference                          : {state.config.get('codec_preference', 'auto').upper()}")
    print(f"  [w] Prefer No-Watermark Streams (uses TikWM)  : {'ON' if state.config.get('prefer_no_watermark', True) else 'OFF'}")
    print(f"  [n] Audio Loudness Normalization (EBU R128)   : {'ON' if state.config.get('audio_loudness_norm', False) else 'OFF'}")
    print(f"  [l] Auto-Download Synchronized Lyrics (.lrc)  : {'ON' if state.config.get('download_lyrics', False) else 'OFF'}")
    print(f"  [r] Native Rust Acceleration Core             : {'ON' if is_rust_enabled() else 'OFF'}")
    print(f"  [b] Back\n")

    choice = ask_text(f"{Fore.CYAN}Enter setting number to toggle/change: {Style.RESET_ALL}", state).lower()
    if choice == "1":
        state.set_config("ask_quality_each_time", not state.config.get("ask_quality_each_time", True))
    elif choice == "2":
        b = ask_text("Enter browser name (chrome, edge, firefox, brave, or off): ", state).lower()
        state.set_config("browser_cookies", "none" if b in ("off", "none", "") else b)
    elif choice == "3":
        modes = ["off", "en", "all"]
        cur = state.config.get("subtitles_mode", "off")
        nxt = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "en"
        state.set_config("subtitles_mode", nxt)
    elif choice == "4":
        lim = ask_text("Enter limit (e.g. 5M, 10M, or off): ", state).lower()
        state.set_config("speed_limit", "none" if lim in ("off", "none", "0", "") else lim)
    elif choice == "5":
        state.set_config("desktop_notifications", not state.config.get("desktop_notifications", True))
    elif choice == "6":
        state.set_config("sound_effects", not state.config.get("sound_effects", True))
    elif choice == "7":
        state.set_config("sponsorblock", not state.config.get("sponsorblock", False))
    elif choice == "8":
        state.set_config("use_download_archive", not state.config.get("use_download_archive", True))
    elif choice == "9":
        w = ask_text("Enter worker count (1-5): ", state)
        if w.isdigit() and 1 <= int(w) <= 5:
            if queue_mgr is not None:
                queue_mgr.set_max_workers(int(w))
            else:
                state.set_config("max_concurrent_downloads", int(w))
    elif choice == "a":
        c_modes = ["auto", "compatibility", "quality"]
        cur_c = state.config.get("codec_preference", "auto")
        nxt_c = c_modes[(c_modes.index(cur_c) + 1) % len(c_modes)] if cur_c in c_modes else "compatibility"
        state.set_config("codec_preference", nxt_c)
        print(f"{Fore.GREEN}[✓] Codec preference switched to: {nxt_c.upper()}{Style.RESET_ALL}")
    elif choice == "w":
        cur_wm = state.config.get("prefer_no_watermark", True)
        state.set_config("prefer_no_watermark", not cur_wm)
    elif choice == "n":
        cur_norm = state.config.get("audio_loudness_norm", False)
        state.set_config("audio_loudness_norm", not cur_norm)
    elif choice == "l":
        cur_lyr = state.config.get("download_lyrics", False)
        state.set_config("download_lyrics", not cur_lyr)
    elif choice == "r":
        if HAS_RUST_CORE:
            new_r = not is_rust_enabled()
            set_rust_enabled(new_r)
            state.set_config("use_rust_core", new_r)
        else:
            print(f"{Fore.YELLOW}[!] ytdlp_rust_core is not compiled.{Style.RESET_ALL}")
    print(f"{Fore.GREEN}[✓] Settings saved.{Style.RESET_ALL}\n")


def handle_user_command(user_input: str, queue_mgr: QueueManager, state: Optional[AppState] = None):
    """Process an entered line from the terminal prompt."""
    state = _resolve_state(state)
    raw = user_input.strip()
    if not raw:
        return

    cmd_lower = raw.lower()

    if cmd_lower in ("q", "exit", "quit"):
        print(f"{Fore.YELLOW}Exiting YT-DLP Workstation. Goodbye!{Style.RESET_ALL}")
        state.stop_requested = True
        return

    if cmd_lower in ("cls", "clear"):
        print_banner(active_workers=queue_mgr.max_workers, state=state)
        return

    first_word = raw.split()[0].lower() if " " in raw else raw.lower()
    arg_part = raw.split(maxsplit=1)[1] if " " in raw else ""

    if first_word in ("?", "help"):
        print_help(arg_part)
        return

    if cmd_lower in ("queue", "qstatus"):
        cmd_queue_status(queue_mgr)
        return

    if cmd_lower == "pause":
        queue_mgr.pause_queue()
        print(f"\n{Fore.YELLOW}[✓] Download queue paused.{Style.RESET_ALL}\n")
        return

    if cmd_lower == "resume":
        queue_mgr.resume_queue()
        print(f"\n{Fore.GREEN}[✓] Download queue resumed.{Style.RESET_ALL}\n")
        return

    if cmd_lower == "clearqueue":
        cnt = queue_mgr.clear_pending()
        print(f"\n{Fore.GREEN}[✓] Cleared {cnt} pending jobs from queue.{Style.RESET_ALL}\n")
        return

    if first_word == "cancel":
        target = arg_part.strip()
        if not target:
            print(f"\n{Fore.RED}[!] Usage: cancel <1..N | job_id | all>{Style.RESET_ALL}\n")
            return
        if target.lower() == "all":
            cnt = queue_mgr.cancel_all()
            print(f"\n{Fore.GREEN}[✓] Cancelled all {cnt} active and pending download(s).{Style.RESET_ALL}\n")
            return
        if queue_mgr.cancel_job(target):
            print(f"\n{Fore.GREEN}[✓] Cancelled job {target}{Style.RESET_ALL}\n")
        else:
            print(f"\n{Fore.RED}[!] Could not find active or pending job: {target}{Style.RESET_ALL}\n")
        return

    if first_word in ("workers", "threads") and arg_part:
        if arg_part.isdigit():
            queue_mgr.set_max_workers(int(arg_part))
            print(f"\n{Fore.GREEN}[✓] Parallel worker concurrency set to: {arg_part}{Style.RESET_ALL}\n")
        return

    if first_word == "fragments":
        value = arg_part.lower()
        if value == "auto":
            state.set_config("parallel_fragments", "auto")
        elif value.isdecimal() and len(value) <= 2 and 1 <= int(value) <= 32:
            state.set_config("parallel_fragments", int(value))
        elif value:
            print("Use 'fragments auto' or 'fragments 1' through 'fragments 32'.")
            return
        mode = "auto" if state.config.get("parallel_fragments", "auto") == "auto" else "manual"
        print(f"New segmented downloads can fetch up to {parallel_fragments(state.config)} "
              f"fragments at once ({mode}).")
        return

    if first_word in ("play", "song", "music", "watch", "view"):
        cmd_play(raw, queue_mgr, state=state)
    elif first_word in ("rank", "ranking", "top") or (first_word.lstrip("#").isdigit() and first_word not in QUALITY_SHORTCUT_MAP and int(first_word.lstrip("#")) < 500):
        cmd_rank(raw, queue_mgr, state=state)
    elif first_word in ("nowm", "watermark", "cleanwm"):
        cmd_nowm(raw, queue_mgr, state=state)
    elif first_word in ("sniff", "extract"):
        cmd_sniff(raw, queue_mgr, state=state)
    elif first_word in ("clean", "delogo", "crop"):
        cmd_clean(raw, state=state)
    elif first_word == "reveal":
        cmd_reveal(raw, state=state)
    elif first_word == "retry":
        cmd_retry(raw, queue_mgr, state=state)
    elif first_word in ("yt", "search", "find"):
        cmd_search(raw, queue_mgr, state=state)
    elif first_word in ("info", "inspect", "details"):
        cmd_inspect(raw, queue_mgr, state=state)
    elif first_word == "spotify":
        if arg_part:
            enqueue_spotify_download(arg_part.strip("\"'"), queue_mgr, state=state)
        else:
            s_url = ask_text("Spotify URL >>> ", state).strip("\"'")
            if s_url:
                enqueue_spotify_download(s_url, queue_mgr, state=state)
    elif first_word in ("archive", "arch"):
        cmd_archive_management(raw, state=state)
    elif first_word == "subs" and arg_part.lower().startswith("list "):
        url = extract_media_url(arg_part[5:].strip())
        if url:
            try:
                subprocess.run([*get_ytdlp_cli_prefix(), "--list-subs", "--", url], check=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                print(f"Subtitle lookup failed ({exc})")
        else:
            print("Usage: subs list <URL>")
    elif first_word in ("sub", "subscription", "subscriptions") or (first_word == "subs" and arg_part.split() and arg_part.split()[0].lower() in ("add", "list", "ls", "rm", "remove", "delete", "toggle", "check", "sync", "poll")):
        cmd_sub(raw, queue_mgr, state=state)
    elif first_word in ("webhook", "webhooks", "hook", "hooks"):
        cmd_webhook(raw, state=state)
    elif first_word in ("batch", "import", "bulk"):
        cmd_batch(raw, queue_mgr, state=state)
    elif first_word == "codec":
        cmd_codec(raw, state=state)
    elif first_word in ("norm", "loudnorm", "loudness"):
        cmd_norm(raw, state=state)
    elif first_word in ("lyrics", "lrc"):
        cmd_lyrics(raw, state=state)
    elif first_word in ("dashboard", "web", "gui", "ui"):
        cmd_dashboard(raw, queue_mgr, state=state)
    elif first_word == "rust":
        cmd_rust(raw, state=state)
    elif first_word in ("site", "website"):
        if arg_part:
            key = arg_part.strip().lower()
            if key in KNOWN_STREAMING_DOMAINS:
                new_site = KNOWN_STREAMING_DOMAINS[key]
            else:
                new_site = arg_part if arg_part.startswith(("http://", "https://")) else f"https://{arg_part}/"
                if not new_site.endswith("/"):
                    new_site += "/"
            state.last_seen_website = new_site
            state.set_config("default_stream_referer", new_site)
            print(f"{Fore.GREEN}[✓] Active streaming site set to: {new_site}{Style.RESET_ALL}\n")
        else:
            print(f"Current Auto-Referer: {state.last_seen_website}")
    elif first_word in ("ref", "referer"):
        tokens = raw.split(maxsplit=2)
        if len(tokens) >= 3:
            r_url, s_url = tokens[1].strip("\"'"), tokens[2].strip("\"'")
        elif len(tokens) == 2:
            r_url, s_url = state.last_seen_website, tokens[1].strip("\"'")
        else:
            r_url = ask_text("Referer URL >>> ", state).strip("\"'") or state.last_seen_website
            s_url = ask_text("Stream URL (.m3u8) >>> ", state).strip("\"'")
        if s_url and (is_valid_media_url(s_url) or s_url.startswith(("http://", "https://"))):
            if not enqueue_with_feedback(queue_mgr, DownloadJob(url=s_url, referer=r_url)):
                return
            print(f"{Fore.GREEN}[+] Queued with Referer [{r_url}]: {s_url}{Style.RESET_ALL}\n")
        else:
            print(f"{Fore.RED}[!] Usage: ref [referer_url] <stream_url>{Style.RESET_ALL}\n")
    elif (
        first_word in ("trim", "clip")
        and len(raw.split(maxsplit=2)) >= 3
        and "-" in raw.split(maxsplit=2)[1]
        and any(ch.isdigit() for ch in raw.split(maxsplit=2)[1])
    ):
        tokens = raw.split(maxsplit=2)
        u = extract_media_url(tokens[2]) or tokens[2]
        auto_ref = auto_detect_referer(u, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
        if not enqueue_with_feedback(queue_mgr, DownloadJob(url=u, referer=auto_ref, download_section=tokens[1])):
            return
        print(f"{Fore.GREEN}[+] Queued clip [{tokens[1]}]: {tokens[2]}{Style.RESET_ALL}\n")
    elif first_word in ("items", "range"):
        tokens = raw.split(maxsplit=2)
        if len(tokens) >= 3:
            u = extract_media_url(tokens[2]) or tokens[2]
            auto_ref = auto_detect_referer(u, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
            if not enqueue_with_feedback(queue_mgr, DownloadJob(url=u, referer=auto_ref, playlist_items=tokens[1])):
                return
            print(f"{Fore.GREEN}[+] Queued playlist items [{tokens[1]}]: {tokens[2]}{Style.RESET_ALL}\n")
    elif first_word == "subs":
        tokens = raw.split(maxsplit=2)
        if len(tokens) >= 3:
            lang, u = tokens[1], extract_media_url(tokens[2]) or tokens[2]
            auto_ref = auto_detect_referer(u, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
            if not enqueue_with_feedback(queue_mgr, DownloadJob(url=u, referer=auto_ref, force_subs=True, sub_lang=lang)):
                return
            print(f"{Fore.GREEN}[+] Queued with subtitles [{lang}]: {u}{Style.RESET_ALL}\n")
        elif len(tokens) == 2 and is_valid_media_url(tokens[1]):
            u = extract_media_url(tokens[1]) or tokens[1]
            auto_ref = auto_detect_referer(u, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
            if not enqueue_with_feedback(queue_mgr, DownloadJob(url=u, referer=auto_ref, force_subs=True, sub_lang="en")):
                return
            print(f"{Fore.GREEN}[+] Queued with English subtitles: {u}{Style.RESET_ALL}\n")
        else:
            print(f"{Fore.RED}[!] Usage: subs [lang] <URL>{Style.RESET_ALL}\n")
    elif first_word == "f":
        u_in = arg_part.strip().strip("\"'") if arg_part else ask_text("Media URL >>> ", state).strip("\"'")
        if u_in:
            u = extract_media_url(u_in) or u_in
            auto_ref = auto_detect_referer(u, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
            custom_fmt = inspect_and_pick_formats(u, referer=auto_ref, state=state)
            if custom_fmt:
                if not enqueue_with_feedback(queue_mgr, DownloadJob(url=u, referer=auto_ref, custom_format_str=custom_fmt)):
                    return
                print(f"{Fore.GREEN}[+] Queued format [{custom_fmt}]: {u}{Style.RESET_ALL}\n")
    elif first_word == "cookies":
        b = arg_part.strip().lower() if arg_part else ask_text("Enter browser (chrome, edge, firefox, brave, or off): ", state).lower()
        val = "none" if b in ("off", "none", "") else b
        state.set_config("browser_cookies", val)
        print(f"{Fore.GREEN}[✓] Browser cookies set to: {val.upper()}{Style.RESET_ALL}\n")
    elif first_word == "limit":
        lim = arg_part.strip().lower() if arg_part else ask_text("Enter speed limit (e.g. 5M, 10M, or off): ", state).lower()
        val = "none" if lim in ("off", "none", "0", "") else lim
        state.set_config("speed_limit", val)
        print(f"{Fore.GREEN}[✓] Speed limit set to: {val.upper()}{Style.RESET_ALL}\n")
    elif first_word == "qmode":
        cur = state.config.get("ask_quality_each_time", True)
        state.set_config("ask_quality_each_time", not cur)
        print(f"{Fore.GREEN}[✓] Ask Quality on Each Download is now: {'ON' if not cur else 'OFF'}{Style.RESET_ALL}\n")
    elif first_word in ("c", "clip"):
        modes = ["auto", "prompt", "off"]
        cur = state.config.get("clipboard_mode", "auto")
        nxt = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "auto"
        state.set_config("clipboard_mode", nxt)
        print(f"{Fore.GREEN}[✓] Clipboard mode set to: {nxt.upper()}{Style.RESET_ALL}\n")
    elif handle_preset_shortcut(first_word, arg_part, queue_mgr, state=state):
        pass
    elif first_word == "sb":
        if arg_part.strip().lower() in ("on", "true", "1"):
            new_val = True
        elif arg_part.strip().lower() in ("off", "false", "0"):
            new_val = False
        else:
            new_val = not state.config.get("sponsorblock", False)
        state.set_config("sponsorblock", new_val)
        print(f"{Fore.GREEN}[✓] SponsorBlock is now: {'ON' if new_val else 'OFF'}{Style.RESET_ALL}\n")
    elif first_word in ("p", "preset"):
        select_preset_menu(state=state)
    elif first_word in ("s", "settings"):
        toggle_settings_menu(state=state, queue_mgr=queue_mgr)
    elif first_word in ("h", "history"):
        if arg_part == "clear":
            state.history_manager.clear_history()
            print(f"{Fore.GREEN}[✓] History cleared.{Style.RESET_ALL}\n")
        else:
            entries = state.history_manager.get_entries(limit=15)
            print(f"\n{Fore.CYAN}═══ RECENT DOWNLOAD HISTORY ═══{Style.RESET_ALL}")
            for it in entries:
                print(f"  [{it.get('timestamp')}] {it.get('status')} - {it.get('title') or it.get('url')} ({it.get('duration', '')})")
            print("")
    elif first_word in ("o", "open"):
        folder = Path(state.config.get("download_dir", DEFAULT_DOWNLOAD_DIR))
        folder.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(str(folder))
        else:
            open_file_or_folder(folder)
    elif first_word in ("d", "dir"):
        new_d = ask_text(f"New folder path (current: {state.config.get('download_dir')}): ", state)
        if new_d:
            Path(new_d).mkdir(parents=True, exist_ok=True)
            state.set_config("download_dir", str(Path(new_d).resolve()))
            print(f"{Fore.GREEN}[✓] Download folder updated.{Style.RESET_ALL}\n")
    elif first_word in ("u", "update"):
        ytdlp_cmd = str(YTDLP_EXE if YTDLP_EXE.exists() else "yt-dlp")
        with CONSOLE.suspend():
            subprocess.run([ytdlp_cmd, "-U"])
    elif first_word in ("name", "title"):
        m_url = extract_media_url(arg_part) if arg_part else None
        if m_url:
            custom_title = arg_part.replace(m_url, "").strip(" \"'-:")
        else:
            custom_title = arg_part.strip(" \"'") if arg_part else ask_text("🎬 Movie/Video Title >>> ", state).strip(" \"'")
            u_in = ask_text("🔗 Media URL >>> ", state).strip(" \"'") if custom_title else ""
            m_url = extract_media_url(u_in) or u_in
        if custom_title and m_url:
            enqueue_media_url(m_url, queue_mgr, state=state, display_title=custom_title)
        else:
            print(f"{Fore.RED}[!] Usage: name <Movie Title> <URL>{Style.RESET_ALL}\n")
    elif first_word == "merge":
        dl_dir = Path(state.config.get("download_dir", DEFAULT_DOWNLOAD_DIR))
        groups = find_fragment_groups(dl_dir)
        if not groups:
            print(f"{Fore.YELLOW}[!] No unmerged *-Frag* files found in {dl_dir}.{Style.RESET_ALL}\n")
        else:
            custom_title = arg_part.strip(" \"'") if arg_part else ask_text("🎬 Output Movie Name (or press Enter for default): ", state).strip(" \"'")
            total_f = sum(len(v) for v in groups.values())
            print(f"\n{Fore.CYAN}[⚡] Merging {total_f} fragments into MP4 video...{Style.RESET_ALL}")
            merge_job_ids = set()

            def _merge_prog(j: DownloadJob):
                merge_job_ids.add(j.id)
                if CONSOLE.live:
                    CONSOLE.set_status(j.id, format_job_progress(j))
                else:
                    sys.stdout.write(
                        format_linux_bar(
                            j.display_title or j.url,
                            j.progress_pct,
                            j.downloaded_str,
                            j.total_str,
                            j.speed_str,
                            j.eta_str,
                            j.fragment_str,
                            status=j.status,
                        )
                    )
                    sys.stdout.flush()

            merged = merge_all_pending_fragments(
                directory=dl_dir,
                output_title=custom_title or None,
                on_progress=_merge_prog,
            )
            for k in merge_job_ids:
                CONSOLE.clear_status(k)
            if len(merged) != len(groups):
                print(f"{Fore.YELLOW}Some merges failed. Recovery files retained.{Style.RESET_ALL}")
            for mp in merged:
                sz_gb = mp.stat().st_size / (1024 ** 3)
                print(f"{Fore.GREEN}[✓] Merged Complete:{Style.RESET_ALL} {Fore.LIGHTGREEN_EX}{mp.name}{Style.RESET_ALL} ({sz_gb:.2f} GB)\n")
    elif is_spotify_url(raw):
        enqueue_spotify_download(raw.strip("\"'"), queue_mgr, state=state)
    elif is_valid_media_url(raw) or GENERIC_URL_REGEX.search(raw):
        m_url = extract_media_url(raw) or raw
        auto_ref = auto_detect_referer(m_url, last_seen_website=state.last_seen_website, default_referer=state.config.get("default_stream_referer", "https://movy.sx/"))
        if auto_ref:
            print(f"\n{Fore.GREEN}[⚡] Auto-detected Cloud Stream! Attached Referer:{Style.RESET_ALL} {Fore.CYAN}{auto_ref}{Style.RESET_ALL}")
        detected_title = None
        if auto_ref or ".m3u8" in m_url.lower() or "/vd/" in m_url.lower():
            detected_title = detect_stream_title(m_url, last_seen_website=state.last_seen_website)
            if detected_title:
                print(f"{Fore.GREEN}[🎬] Auto-detected Movie Title:{Style.RESET_ALL} {Fore.LIGHTGREEN_EX}{detected_title}{Style.RESET_ALL}")
        job = DownloadJob(url=m_url, referer=auto_ref, display_title=detected_title)
        if state.config.get("ask_quality_each_time", True):
            chosen_preset, custom_fmt = prompt_video_quality(m_url, referer=auto_ref, state=state, job=job)
            if chosen_preset is not None or custom_fmt is not None:
                job.preset_override = chosen_preset
                job.custom_format_str = custom_fmt
                if not enqueue_with_feedback(queue_mgr, job):
                    return
                title_note = f"{Fore.LIGHTGREEN_EX}{job.display_title}{Style.RESET_ALL} — " if job.display_title else ""
                ref_note = f" {Fore.LIGHTBLACK_EX}(referer: {auto_ref}){Style.RESET_ALL}" if auto_ref else ""
                print(f"{Fore.GREEN}[+] Queued{Style.RESET_ALL} {Fore.CYAN}[{job.id}]{Style.RESET_ALL} {title_note}{m_url}{ref_note}\n")
        else:
            if not enqueue_with_feedback(queue_mgr, job):
                return
            title_note = f"{Fore.LIGHTGREEN_EX}{job.display_title}{Style.RESET_ALL} — " if job.display_title else ""
            ref_note = f" {Fore.LIGHTBLACK_EX}(referer: {auto_ref}){Style.RESET_ALL}" if auto_ref else ""
            print(f"{Fore.GREEN}[+] Queued{Style.RESET_ALL} {Fore.CYAN}[{job.id}]{Style.RESET_ALL} {title_note}{m_url}{ref_note}\n")
    else:
        print(f"{Fore.RED}[!] Unrecognized command or invalid URL. Type 'help' for command list.{Style.RESET_ALL}\n")
