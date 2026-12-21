"""
HLS / DASH Fragment Stitcher and FFmpeg Container Remuxer.

Stitches numbered `*-Frag<N>` files into a single contiguous media file with
real-time terminal progress reporting, handles split/appended `ftyp` streams
caused by `--no-part` filename collisions, and runs `ffmpeg -c copy` to build
a clean, fast-seeking MP4 container.

Automatically accelerates directory scanning, MP4 ISO BMFF box walking, stream
splitting, and 16 MiB zero-GIL buffered stitching via `ytdlp_rust_core` when
compiled, with a seamless pure-Python fallback.
"""

__all__ = [
    "find_fragment_groups",
    "inspect_mp4_boxes",
    "merge_fragment_group",
    "merge_all_pending_fragments",
]

import re
import shutil
import tempfile
import time
import struct
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..core.config import DEFAULT_DOWNLOAD_DIR
from ..core.state import DownloadJob
from ..utils.system import sanitize_filename, set_console_title, reset_console_title
from .fragment_registry import claimed_by_others, owned_bases
from .media_output import remux_and_publish
from .rust_accel import is_rust_enabled, rust_core

_FRAG_RE = re.compile(r"^(?P<base>.+?)-Frag(?P<num>\d+)$")


def find_fragment_groups(
    directory: Path = DEFAULT_DOWNLOAD_DIR,
    for_job: Optional[str] = None,
) -> Dict[str, List[Tuple[int, Path]]]:
    """
    Scan `directory` for `*-Frag<N>` files and group them by base filename.
    Returns `{base_filename: [(frag_num, Path), ...]}` sorted by `frag_num`.

    Groups whose base is claimed by another active job (see fragment_registry)
    are skipped, so concurrent workers never stitch each other's live fragments.
    """
    directory = Path(directory)
    if not directory.exists():
        return {}

    protected = claimed_by_others(for_job)
    allowed = owned_bases(for_job, directory) if for_job is not None else None
    if allowed == set():
        return {}

    if is_rust_enabled() and rust_core is not None:
        raw_groups = rust_core.find_fragment_groups(str(directory), list(protected))
        return {
            base: [(int(num), Path(p_str)) for num, p_str in items]
            for base, items in raw_groups.items()
            if allowed is None or base in allowed
        }

    groups: Dict[str, List[Tuple[int, Path]]] = {}
    for p in directory.iterdir():
        m = _FRAG_RE.match(p.name)
        if not m:
            continue
        base = m.group("base")
        if base in protected or (allowed is not None and base not in allowed) or not p.is_file():
            continue
        num = int(m.group("num"))
        groups.setdefault(base, []).append((num, p))

    for base in groups:
        groups[base].sort(key=lambda item: item[0])

    return groups


def inspect_mp4_boxes(file_path: Path) -> List[Tuple[str, int, int]]:
    """
    Inspect top-level ISO BMFF (MP4/MOV) boxes in `file_path`.
    Returns `[(fourcc, byte_offset, byte_size), ...]`.
    """
    file_path = Path(file_path)
    if not file_path.exists():
        return []

    if is_rust_enabled() and rust_core is not None:
        try:
            return [
                (str(fourcc), int(offset), int(size))
                for fourcc, offset, size in rust_core.inspect_mp4_boxes(str(file_path))
            ]
        except Exception:
            return []

    total_size = file_path.stat().st_size
    boxes: List[Tuple[str, int, int]] = []
    try:
        with open(file_path, "rb") as f:
            pos = 0
            while pos + 8 <= total_size:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                sz, btype = struct.unpack(">I4s", hdr)
                fourcc = btype.decode("utf-8", errors="replace")
                raw_sz = sz
                if sz == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    sz = struct.unpack(">Q", ext)[0]
                    if sz < 16:
                        break
                elif sz == 0:
                    sz = total_size - pos
                elif sz < 8:
                    break

                boxes.append((fourcc, pos, sz))
                if raw_sz == 0 or pos + sz > total_size:
                    break
                pos += sz
    except Exception:
        return []
    return boxes


def _find_embedded_second_ftyp_offset(file_path: Path) -> Optional[int]:
    """
    Check if `file_path` contains a second concatenated MP4 stream (`ftypisom`)
    appended onto an existing MP4 file (caused by `--no-part` filename collision).
    Walks top-level MP4 boxes from byte 0; if a second `ftyp` box is encountered
    after `moov`/`mdat`, returns its exact byte offset.
    """
    file_path = Path(file_path)
    if not file_path.exists():
        return None

    if is_rust_enabled() and rust_core is not None:
        res = rust_core.find_embedded_second_ftyp_offset(str(file_path))
        return int(res) if res is not None else None

    total_size = file_path.stat().st_size
    if total_size < 1024:
        return None

    try:
        with open(file_path, "rb") as f:
            pos = 0
            seen_first_ftyp = False
            seen_media_box = False
            while pos + 8 <= total_size:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                sz, btype = struct.unpack(">I4s", hdr)
                if sz == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    sz = struct.unpack(">Q", ext)[0]
                    if sz < 16:
                        break
                elif sz == 0:
                    break
                elif sz < 8:
                    break

                if btype == b"ftyp":
                    if not seen_first_ftyp:
                        seen_first_ftyp = True
                    elif seen_media_box and pos > 0:
                        return pos
                elif btype in (b"moov", b"mdat", b"moof"):
                    seen_media_box = True

                pos += sz
    except Exception:
        return None

    return None


def merge_fragment_group(
    directory: Path,
    base_name: str,
    frags: List[Tuple[int, Path]],
    output_title: Optional[str] = None,
    job: Optional[DownloadJob] = None,
    on_progress: Optional[Callable[[DownloadJob], None]] = None,
) -> Optional[Path]:
    """
    Stitch all `(frag_num, frag_path)` for `base_name` into a single `.mp4`,
    reporting live progress via `on_progress(job)`. Deletes `-Frag*` and `.ytdl`
    files once merged and remuxes the MP4 container with FFmpeg `-c copy`.
    """
    directory = Path(directory)
    base_file = directory / base_name
    ytdl_file = directory / f"{base_name}.ytdl"

    if not frags:
        return base_file if base_file.exists() else None

    if job is None:
        job = DownloadJob(
            url=base_name,
            display_title=output_title or base_name,
        )
    elif output_title:
        job.display_title = output_title

    job.status = "DOWNLOADING"

    # Keep the original .part file as input, but recover to the media container.
    media_file = base_file.with_suffix("") if base_file.suffix.lower() == ".part" else base_file
    extensions = (".mp4", ".mkv", ".webm", ".m4a", ".mov", ".ts")
    default_ext = media_file.suffix if media_file.suffix.lower() in extensions else ".mp4"
    destination = directory / sanitize_filename(output_title) if output_title else media_file
    if destination.suffix.lower() not in extensions:
        destination = directory / (destination.name + default_ext)

    split_offset = _find_embedded_second_ftyp_offset(base_file) if base_file.exists() else None

    def _emit_merge_progress(
        written_bytes: int,
        grand_total_bytes: int,
        prefix_bytes: int,
        elapsed_secs: float,
        idx: int,
        total_frags: int,
    ) -> None:
        elapsed = max(0.001, elapsed_secs)
        speed_bps = max(0, written_bytes - prefix_bytes) / elapsed
        rem_bps = max(0, grand_total_bytes - written_bytes)
        eta_s = int(rem_bps / speed_bps) if speed_bps > 0 else 0

        job.progress_pct = round((written_bytes / max(1, grand_total_bytes)) * 100.0, 1)
        if grand_total_bytes >= 1024 ** 3:
            job.downloaded_str = f"{written_bytes / (1024 ** 3):.2f}GiB"
            job.total_str = f"{grand_total_bytes / (1024 ** 3):.2f}GiB"
        else:
            job.downloaded_str = f"{written_bytes / (1024 ** 2):.1f}MiB"
            job.total_str = f"{grand_total_bytes / (1024 ** 2):.1f}MiB"
        job.speed_str = f"{speed_bps / (1024 ** 2):.0f}MiB/s"
        m, s = divmod(eta_s, 60)
        job.eta_str = f"{m:02d}:{s:02d}"
        job.fragment_str = f"{idx}/{total_frags}"

        set_console_title(f"[Merging {job.progress_pct:.1f}% ({idx}/{total_frags})] YT-DLP Workstation")
        if on_progress:
            on_progress(job)

    if job.is_cancelled.is_set():
        job.status = "CANCELLED"
        return None
    inputs = [path for _, path in frags]
    try:
        with tempfile.TemporaryDirectory(dir=directory, prefix=".merge-") as tmp:
            target_file = Path(tmp) / "stream.bin"
            if base_file.is_file():
                with base_file.open("rb") as src, target_file.open("wb") as dst:
                    src.seek(split_offset or 0)
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            expected = (target_file.stat().st_size if target_file.exists() else 0)
            expected += sum(path.stat().st_size for path in inputs)
            if is_rust_enabled() and rust_core is not None:
                frag_path_strs = [str(p) for _, p in frags]
                _, was_cancelled = rust_core.stitch_fragments(
                    str(target_file),
                    frag_path_strs,
                    False,
                    100,
                    job.is_cancelled.is_set,
                    _emit_merge_progress,
                )
                if was_cancelled:
                    job.status = "CANCELLED"
                    return None
            else:
                total_frags = len(frags)
                prefix_bytes = target_file.stat().st_size if target_file.exists() else 0
                grand_total_bytes = expected
                written_bytes = prefix_bytes

                start_t = time.time()
                last_ui_ts = 0.0

                with open(target_file, "ab") as out_f:
                    for idx, (frag_num, frag_path) in enumerate(frags, 1):
                        if job.is_cancelled.is_set():
                            job.status = "CANCELLED"
                            return None

                        with open(frag_path, "rb") as in_f:
                            while True:
                                buf = in_f.read(8 * 1024 * 1024)
                                if not buf:
                                    break
                                out_f.write(buf)
                                written_bytes += len(buf)

                        now_mono = time.monotonic()
                        if idx == 1 or idx == total_frags or (now_mono - last_ui_ts) >= 0.1:
                            last_ui_ts = now_mono
                            _emit_merge_progress(
                                written_bytes=written_bytes,
                                grand_total_bytes=grand_total_bytes,
                                prefix_bytes=prefix_bytes,
                                elapsed_secs=time.time() - start_t,
                                idx=idx,
                                total_frags=total_frags,
                            )

                    out_f.flush()

            if target_file.stat().st_size != expected:
                raise OSError("Incomplete fragment merge")
            job.status = "PROCESSING"
            if on_progress:
                on_progress(job)
            result = remux_and_publish(target_file, destination, job)
            if result is None:
                job.status = "CANCELLED" if job.is_cancelled.is_set() else "FAILED"
                job.error_message = "Could not remux fragments. Recovery files retained."
                return None
    except OSError as exc:
        job.status = "FAILED"
        job.error_message = str(exc)
        return None
    finally:
        reset_console_title()

    for path in [*inputs, ytdl_file]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    job.saved_filename = result.name
    job.output_path = str(result)
    job.status = "COMPLETED"
    job.progress_pct = 100.0
    if on_progress:
        on_progress(job)
    return result


def merge_all_pending_fragments(
    directory: Path = DEFAULT_DOWNLOAD_DIR,
    output_title: Optional[str] = None,
    on_progress: Optional[Callable[[DownloadJob], None]] = None,
) -> List[Path]:
    """Find and merge all pending `*-Frag<N>` groups in `directory`."""
    groups = find_fragment_groups(directory)
    merged_files: List[Path] = []
    for base_name, frags in groups.items():
        out = merge_fragment_group(
            directory=directory,
            base_name=base_name,
            frags=frags,
            output_title=output_title if len(groups) == 1 else None,
            on_progress=on_progress,
        )
        if out is not None:
            merged_files.append(out)
    return merged_files
