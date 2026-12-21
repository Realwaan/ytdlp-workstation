"""Isolate resumable direct HTTP transfers by source, version and request."""

import hashlib
import re
import urllib.parse
import urllib.request
from contextlib import contextmanager, suppress
from http.client import HTTPException
from pathlib import Path

from ..core.config import DEFAULT_DOWNLOAD_DIR


def _source_version(job, config):
    if (not config.get("resume_direct_downloads", False) or job.download_section
            or job.force_playlist or job.playlist_items or job.custom_output_template
            or job.referer or job.headers or job.custom_format_str
            or config.get("browser_cookies", "none") != "none"
            or config.get("cookies_file", "none") != "none"):
        return None
    parsed = urllib.parse.urlsplit(job.url)
    if parsed.scheme not in ("http", "https") or parsed.username:
        return None
    if Path(parsed.path).suffix.lower() not in {
        ".mp4", ".webm", ".mkv", ".mov", ".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg"
    }:
        return None
    try:
        req = urllib.request.Request(job.url, method="HEAD", headers={"Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=4) as response:
            fields = response.headers
            etag = fields.get("ETag", "")
            length = int(fields.get("Content-Length", "0"))
            if (response.status == 200 and response.geturl() == job.url
                    and fields.get("Accept-Ranges", "").lower() == "bytes"
                    and fields.get("Content-Encoding", "identity") == "identity"
                    and re.fullmatch(r'"[!#-~]+"', etag) and length > 0):
                return etag, length
    except (HTTPException, OSError, ValueError):
        pass
    return None


@contextmanager
def transfer_config(job, config):
    """Resume only within one job or its retry. An ETag change gets a new folder."""
    version = _source_version(job, config)
    if not version:
        yield config
        return
    etag, length = version
    identity = (job.resume_id or job.retry_of or job.id, job.url, job.preset_override, etag, length)
    digest = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
    target = Path(job.target_dir or config.get("download_dir", DEFAULT_DOWNLOAD_DIR))
    folder = target / ".workstation-parts" / digest
    if folder.exists() and any(path.stat().st_size >= length for path in folder.glob("*.part")):
        # An oversized partial could trigger an HTTP 416 false success.
        yield config
        return
    try:
        yield {**config, "_resume": (job.url, str(folder.absolute()), etag)}
    finally:
        # Never delete data left by an interrupted transfer.
        with suppress(OSError):
            folder.rmdir()
            folder.parent.rmdir()
