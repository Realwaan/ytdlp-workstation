"""
Configuration management and filesystem path resolution.
Handles portable installation vs user-home directory data storage.
"""

import os
import sys
import json
import threading
import importlib.util
from pathlib import Path
from typing import Dict, Any, List, Optional

# Root repository or package directory
MODULE_DIR = Path(__file__).resolve().parent.parent.parent


def _detect_portable_mode() -> bool:
    """Check if workstation is running in portable folder mode or installed globally."""
    try:
        if (MODULE_DIR / "run.bat").exists() or (MODULE_DIR / "scripts" / "setup.bat").exists() or (MODULE_DIR / "setup.bat").exists():
            test_file = MODULE_DIR / f".write_test.{os.getpid()}"
            test_file.touch()
            test_file.unlink(missing_ok=True)
            return True
    except (PermissionError, OSError):
        pass
    return False


IS_PORTABLE = _detect_portable_mode()

if IS_PORTABLE:
    BASE_DIR = MODULE_DIR
    BIN_DIR = BASE_DIR / "bin"
    DATA_DIR = BASE_DIR / "data"
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USER_DATA_DIR = DATA_DIR
    DEFAULT_DOWNLOAD_DIR = MODULE_DIR / "downloads"
else:
    USER_DATA_DIR = Path.home() / ".ytdlp-workstation"
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    BASE_DIR = USER_DATA_DIR
    BIN_DIR = BASE_DIR / "bin"
    DATA_DIR = USER_DATA_DIR
    DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "YT-DLP"

# Optional overrides (used by the test suite so it never touches the user's real
# config.json / history.json / workstation.db / downloads folder).
_DATA_DIR_OVERRIDE = os.environ.get("YTDLP_WS_DATA_DIR")
if _DATA_DIR_OVERRIDE:
    DATA_DIR = USER_DATA_DIR = Path(_DATA_DIR_OVERRIDE)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
_DOWNLOAD_DIR_OVERRIDE = os.environ.get("YTDLP_WS_DOWNLOAD_DIR")
if _DOWNLOAD_DIR_OVERRIDE:
    DEFAULT_DOWNLOAD_DIR = Path(_DOWNLOAD_DIR_OVERRIDE)


def _find_binary(name: str) -> Path:
    """Locate executable in bin/ subfolder or root folder."""
    if (BIN_DIR / name).exists():
        return BIN_DIR / name
    if (BASE_DIR / name).exists():
        return BASE_DIR / name
    return BIN_DIR / name


YTDLP_EXE = _find_binary("yt-dlp.exe")
FFMPEG_EXE = _find_binary("ffmpeg.exe")
FFPROBE_EXE = _find_binary("ffprobe.exe")
ARIA2C_EXE = _find_binary("aria2c.exe")

_HAS_YTDLP_MOD: Optional[bool] = None


def get_ytdlp_cli_prefix() -> List[str]:
    """Return the fastest CLI command prefix to invoke yt-dlp.

    Prefers `python -m yt_dlp` when the yt_dlp module is installed in the
    active interpreter (~700ms startup, zero %TEMP% unpacking) over the
    PyInstaller one-file `bin/yt-dlp.exe` (~1,550ms unpack per call).
    """
    global _HAS_YTDLP_MOD
    if _HAS_YTDLP_MOD is None:
        _HAS_YTDLP_MOD = importlib.util.find_spec("yt_dlp") is not None
    if _HAS_YTDLP_MOD and sys.executable:
        return [sys.executable, "-m", "yt_dlp"]
    if YTDLP_EXE.exists():
        return [str(YTDLP_EXE)]
    return ["yt-dlp"]

# Ensure binary paths are appended to PATH so bundled binaries are found
for _p in [str(BIN_DIR), str(BASE_DIR), str(MODULE_DIR)]:
    if _p not in os.environ.get("PATH", ""):
        os.environ["PATH"] = _p + os.pathsep + os.environ.get("PATH", "")

# Key file paths (organized in data/ folder)
CONFIG_FILE = DATA_DIR / "config.json" if (DATA_DIR / "config.json").exists() else (USER_DATA_DIR / "config.json")
HISTORY_FILE = DATA_DIR / "history.json"
ARCHIVE_FILE = DATA_DIR / "archive.txt"

DEFAULT_CONFIG: Dict[str, Any] = {
    "clipboard_mode": "auto",           # 'auto', 'prompt', 'off'
    "ask_quality_each_time": True,      # Prompt single-key quality picker per download
    "default_stream_referer": "https://movy.sx/",
    "preset": 1,                        # Default preset ID (1-12)
    "download_dir": str(DEFAULT_DOWNLOAD_DIR),
    "sound_effects": True,
    "desktop_notifications": True,
    "browser_cookies": "none",          # 'none', 'chrome', 'edge', 'firefox', 'brave', etc.
    "cookies_file": "none",             # Netscape formatted cookies.txt path or 'none'
    "subtitles_mode": "off",            # 'off', 'en', 'all'
    "speed_limit": "none",              # 'none', '5M', '10M', etc.
    "parallel_fragments": "auto",       # Per segmented download, independent of queue workers
    "sponsorblock": False,              # Auto-skip sponsored YouTube segments
    "media_filter_only": True,          # Filter clipboard to only known media domains/extensions
    "max_concurrent_downloads": 2,      # Multi-worker parallel downloads (1 to 5)
    "stall_timeout": 300,               # Kill downloads with no output for this many seconds (0 = disabled)
    "verify_media": True,                # Check reported media streams with FFprobe when available
    "resume_direct_downloads": True,    # Resume direct files only with a matching strong ETag
    "use_download_archive": True,       # Auto-skip already downloaded media in playlists
    "codec_preference": "auto",         # 'auto', 'compatibility' (H.264/AAC), 'quality' (AV1/VP9)
    "music_engine_provider": "ytm",     # 'ytm' (YouTube Music clean studio) or 'yt' (Standard YouTube)
    "prefer_no_watermark": True,        # Prefer clean unwatermarked streams (TikTok, Douyin, CapCut, etc.)
    "audio_loudness_norm": False,       # EBU R128 audio normalization (-af loudnorm) for audio extraction
    "download_lyrics": False,           # Auto-fetch synchronized .lrc lyrics for Spotify/music downloads
    "web_port": 8484,                   # Port for optional local web dashboard
    "use_rust_core": True,              # Enable native PyO3 Rust core acceleration when compiled
    "rust_hls_turbo": True,             # Enable zero-fragment-file Tokio HTTP/2 HLS (.m3u8) downloader
}


def speed_limit(config: Dict[str, Any]) -> Optional[str]:
    """Normalize disabled settings before choosing a downloader or building flags."""
    rate = str(config.get("speed_limit") or "").strip()
    return None if rate.lower() in ("", "none", "off", "0", "unlimited") else rate


def parallel_fragments(config: Dict[str, Any]) -> int:
    """Use the Rust engine's full window for a single uncapped download."""
    count = config.get("parallel_fragments", "auto")
    if isinstance(count, int) and not isinstance(count, bool) and 1 <= count <= 32:
        return count
    if config.get("max_concurrent_downloads", 2) == 1 and not speed_limit(config):
        return 32
    return 16


class ConfigManager:
    """Thread-safe configuration manager."""

    def __init__(self, config_path: Path = CONFIG_FILE):
        self.config_path = config_path
        self._lock = threading.RLock()
        self._config = self.load()

    def load(self) -> Dict[str, Any]:
        with self._lock:
            cfg = DEFAULT_CONFIG.copy()
            if self.config_path.exists():
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            cfg.update(data)
                except Exception:
                    pass
            return cfg

    def save(self) -> bool:
        with self._lock:
            temp_path = self.config_path.with_name(
                f"{self.config_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(self._config, f, indent=4)
                temp_path.replace(self.config_path)
                return True
            except Exception:
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception:
                    pass
                return False

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._config[key] = value
            self.save()

    def update(self, mapping: Dict[str, Any]) -> None:
        with self._lock:
            self._config.update(mapping)
            self.save()

    @property
    def data(self) -> Dict[str, Any]:
        with self._lock:
            return self._config
