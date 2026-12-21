"""
System operations: Disk space metrics, file cleanup, console title, and dependency bootstrapping.
"""

import os
import sys
import re
import time
import shutil
import ctypes
import subprocess
from pathlib import Path
from typing import Any, Union
from ..core.config import BASE_DIR, BIN_DIR, YTDLP_EXE, FFMPEG_EXE, DEFAULT_DOWNLOAD_DIR


_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def sanitize_filename(name: str) -> str:
    """Sanitize string for safe cross-platform filesystem usage."""
    if not name:
        return "Untitled"
    name = re.sub(r'[\x00-\x1f\x7f\\/*?:"<>|]', "", str(name))
    name = name.strip().rstrip(" .")
    if not name or name in (".", ".."):
        return "Untitled"
    stem = name.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    return name


def cleanup_orphaned_fragments(directory: Path = None, for_job: str = None) -> None:
    """Only clean a job's own fragments. No job means explicit manual cleanup."""
    from ..engine.fragment_registry import claimed_by_others, owned_bases

    folder = Path(directory or DEFAULT_DOWNLOAD_DIR)
    protected = claimed_by_others(for_job)
    allowed = owned_bases(for_job, folder) if for_job is not None else None
    if allowed == set() or not folder.is_dir():
        return
    for path in folder.glob("*-Frag*"):
        match = re.fullmatch(r"(.+)-Frag[0-9]+(?:\.part)?", path.name)
        if not match or match[1] in protected or (allowed is not None and match[1] not in allowed):
            continue
        try:
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError:
            continue


def get_free_disk_space_gb(directory: Path = None) -> float:
    """Return free disk space in Gigabytes for target directory."""
    target = Path(directory or DEFAULT_DOWNLOAD_DIR)
    try:
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(target)
        return round(usage.free / (1024 ** 3), 1)
    except Exception:
        return -1.0


_last_title = ""
_last_title_ts = 0.0


def set_console_title(title: str, force: bool = False) -> None:
    """Update Windows console title bar (throttled to ~10 Hz unless forced)."""
    global _last_title, _last_title_ts
    if os.name == "nt":
        now = time.monotonic()
        if not force and (title == _last_title or (now - _last_title_ts) < 0.10):
            return
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(title)
            _last_title = title
            _last_title_ts = now
        except Exception:
            pass


def reset_console_title() -> None:
    """Reset console title to default workstation title."""
    set_console_title("★ YT-DLP Supercharged Workstation ★", force=True)


def open_file_or_folder(target: Any) -> bool:
    """Open a file or directory with system default handler (Windows, macOS, Linux)."""
    try:
        p = Path(target)
        if not p.exists():
            return False
        if os.name == "nt":
            if hasattr(os, "startfile"):
                os.startfile(str(p))
            else:
                subprocess.run(["cmd", "/c", "start", "", str(p)], check=False)
            return True
        elif sys.platform == "darwin":
            subprocess.run(["open", str(p)], check=False)
            return True
        else:
            subprocess.run(["xdg-open", str(p)], check=False)
            return True
    except Exception:
        return False


def reveal_in_file_manager(target: Any) -> bool:
    """Reveal a file or directory in the system file manager."""
    try:
        p = Path(target)
        if not p.exists():
            return False
        if os.name == "nt":
            if p.is_file():
                subprocess.run(["explorer.exe", f"/select,{str(p.resolve())}"], check=False)
            else:
                subprocess.run(["explorer.exe", str(p.resolve())], check=False)
            return True
        elif sys.platform == "darwin":
            subprocess.run(["open", "-R", str(p.resolve())], check=False)
            return True
        else:
            folder = p.parent if p.is_file() else p
            subprocess.run(["xdg-open", str(folder.resolve())], check=False)
            return True
    except Exception:
        return False


def bootstrap_workstation_environment() -> None:
    """Auto-detects missing core dependencies and bootstraps them."""
    bin_str = str(BIN_DIR)
    cur_path = os.environ.get("PATH", "")
    if bin_str.lower() not in cur_path.lower():
        os.environ["PATH"] = f"{bin_str}{os.pathsep}{cur_path}"

    missing_pkgs = []
    try:
        import colorama
    except ImportError:
        missing_pkgs.append("colorama")
    try:
        import pyperclip
    except ImportError:
        missing_pkgs.append("pyperclip")

    if missing_pkgs:
        try:
            print(f"[*] Installing recommended Python libraries: {', '.join(missing_pkgs)}...")
            subprocess.run([sys.executable, "-m", "pip", "install", *missing_pkgs, "--quiet"], check=False)
        except Exception:
            pass

    has_ytdlp = YTDLP_EXE.exists() or shutil.which("yt-dlp")
    if not has_ytdlp:
        print("[*] yt-dlp binary not found. Downloading latest official yt-dlp.exe from GitHub...")
        try:
            import urllib.request
            url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
            urllib.request.urlretrieve(url, str(YTDLP_EXE))
            print("[✓] yt-dlp.exe downloaded successfully.")
        except Exception as e:
            print(f"[!] Note: yt-dlp.exe could not be auto-downloaded: {e}")
            print("    Please run setup.bat or install yt-dlp manually.")

    has_ffmpeg = FFMPEG_EXE.exists() or shutil.which("ffmpeg")
    if not has_ffmpeg:
        print("[!] Note: FFmpeg is not detected in this folder or in system PATH.")
        print("    Run 'setup.bat' to auto-download and install FFmpeg.")
