"""Stage FFmpeg output privately and publish it without overwriting another job."""

import itertools
import subprocess
from pathlib import Path
from typing import Optional

from ..core.config import FFMPEG_EXE
from ..core.state import DownloadJob


def existing_output(job: DownloadJob, target: str) -> Optional[Path]:
    """Resolve only an engine-reported file. Never look for a recent substitute."""
    if not job.output_path:
        return None
    path = Path(job.output_path)
    if path.parent == Path("."):
        path = Path(target) / path
    if path.suffix.lower() in {".part", ".ytdl", ".aria2", ".jpg", ".png", ".webp", ".jpeg"}:
        return None
    try:
        return path.absolute() if path.is_file() and path.stat().st_size else None
    except OSError:
        return None


def confirm_output(job: DownloadJob, target: str) -> bool:
    """An archive-only skip is the only successful run without an output file."""
    path = existing_output(job, target)
    if path is None:
        if job.was_archive_skipped:
            job.output_path = ""
            job.saved_filename = ""
            return True
        job.error_message = "yt-dlp finished without a non-empty media file"
        return False
    job.saved_filename = path.name
    job.output_path = str(path)
    job.was_archive_skipped = False
    return True


def remux_and_publish(source: Path, destination: Path, job: DownloadJob) -> Optional[Path]:
    """Source must live in the job's private directory on the destination volume."""
    if job.is_cancelled.is_set():
        return None
    staged = source.with_name("remux" + (destination.suffix or ".mp4"))
    ffmpeg = str(FFMPEG_EXE) if FFMPEG_EXE.exists() else "ffmpeg"
    args = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output", "-i", str(source),
            "-map", "0:v?", "-map", "0:a?", "-c", "copy"]
    if staged.suffix.lower() in (".mp4", ".mov", ".m4a"):
        args += ["-movflags", "+faststart"]
    try:
        result = subprocess.run([*args, str(staged)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, check=False)
        if result.returncode or not staged.is_file() or not staged.stat().st_size:
            return None
        for index in itertools.count(1):
            if job.is_cancelled.is_set():
                return None
            candidate = destination if index == 1 else destination.with_name(
                f"{destination.stem} ({index}){destination.suffix}"
            )
            try:
                candidate.touch(exist_ok=False)
            except FileExistsError:
                continue
            try:
                return staged.replace(candidate)
            except OSError:
                candidate.unlink(missing_ok=True)
                raise
    except OSError:
        return None
