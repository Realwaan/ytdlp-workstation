"""Validate queued media before committing new yt-dlp archive records."""

import json
import logging
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..core.config import FFPROBE_EXE


def check_media(path: Path, probe: str):
    """Sample packets near the start. Artwork alone is not a playable stream."""
    args = [probe, "-v", "error", "-protocol_whitelist", "file", "-read_intervals", "%+#128",
            "-count_packets", "-show_entries",
            "stream=codec_type,nb_read_packets:stream_disposition=attached_pic",
            "-of", "json", "-i", str(path.absolute())]
    try:
        result = subprocess.run(args, capture_output=True, timeout=20, check=False)
        if result.returncode == 0:
            for stream in json.loads(result.stdout).get("streams", []):
                if (stream.get("codec_type") in ("audio", "video")
                        and not stream.get("disposition", {}).get("attached_pic")
                        and str(stream.get("nb_read_packets", "")).isdigit()
                        and int(stream["nb_read_packets"]) > 0):
                    return
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not verify {path.name} with FFprobe: {exc}") from exc
    raise ValueError(f"FFprobe found no playable audio or video in {path.name}. "
                     "File retained. Inspect or move it before retrying.")


@contextmanager
def staged_archive(path):
    """The engine may append before we can probe media. Isolate its writes."""
    if path is None:
        yield None, 0
        return
    with tempfile.TemporaryDirectory(prefix="workstation-archive-") as folder:
        staged = Path(folder) / "archive.txt"
        if path.is_file():
            shutil.copyfile(path, staged)
        else:
            staged.touch()
        with staged.open("rb+") as stream:
            stream.seek(0, 2)
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            offset = stream.tell()
        yield staged, offset


def checked_download(engine, job, config, archive_path, history, progress):
    """Run once and commit the job's new archive IDs only after successful checks."""
    probe = None
    if config.get("verify_media", True):
        probe = str(FFPROBE_EXE) if FFPROBE_EXE.is_file() else shutil.which("ffprobe")
        if not probe:
            logging.warning("FFprobe unavailable. Using basic output checks only.")
    if not probe:
        return engine(job, config, archive_path=archive_path, on_progress=progress)

    def engine_progress(current):
        # Only the queue can report completion once the final media has passed verification.
        if current.status != "COMPLETED":
            progress(current)

    with staged_archive(archive_path) as (archive, offset):
        if not engine(job, config, archive_path=archive, on_progress=engine_progress):
            return False
        if job.was_archive_skipped:
            return True
        job.status = "VERIFYING"
        progress(job)
        for name in dict.fromkeys(job.final_outputs or [job.output_path]):
            if job.is_cancelled.is_set():
                return False
            if not name:
                raise ValueError("No media path available to verify")
            path = Path(name)
            if path.parent == Path("."):
                path = Path(job.target_dir or config.get("download_dir", ".")) / path
            check_media(path, probe)
        if job.is_cancelled.is_set():
            return False
        if archive is not None:
            with archive.open("rb") as stream:
                stream.seek(offset)
                for line in stream:
                    extractor, _, video_id = line.decode("utf-8", errors="replace").strip().partition(" ")
                    if extractor and video_id:
                        history.add_archive_entry(extractor, video_id)
        return True
