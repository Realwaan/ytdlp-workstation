"""
Multi-worker concurrent download queue manager.
Supports parallel downloads, job cancellation, priority reordering, and queue lifecycle controls.
"""

__all__ = ["QueueManager"]

import os
import sqlite3
import time
import logging
import threading
import collections
from pathlib import Path
from typing import Dict, List, Optional, Callable
from .journal import QueueJournal
from ..core.retry import retry_options
from ..core.state import DownloadJob, STATE, AppState
from ..core.config import DEFAULT_DOWNLOAD_DIR
from ..engine.format_builder import _resolve_preset
from ..engine.verification import checked_download
from ..engine.resume import transfer_config
from ..core.events import BUS, EventType
from ..engine.native_engine import execute_download_job
from ..engine.process_supervisor import SUPERVISOR
from ..extractors.spotify import embed_cover_art_ffmpeg
from ..extractors.lyrics import fetch_and_save_lyrics_for_media
from ..utils.system import get_free_disk_space_gb
from ..utils.notifications import play_sound, send_windows_toast


class QueueManager:
    """Thread-safe multi-worker concurrent download queue."""

    def __init__(self, max_workers: int = 2, state: Optional[AppState] = None,
                 *, journal_path: Optional[Path] = None):
        self.state = state or STATE
        self.max_workers = max(1, min(5, max_workers))
        self.lock = threading.Lock()
        self._wake = threading.Condition(self.lock)
        self.pending_queue: collections.deque[DownloadJob] = collections.deque()
        self.active_jobs: Dict[str, DownloadJob] = {}
        self._on_success: Dict[str, Callable[[], None]] = {}
        self.completed_jobs: List[DownloadJob] = []
        self.is_paused = False
        self.stop_requested = False

        self.on_job_started: Optional[Callable[[DownloadJob, str], None]] = None
        self.on_job_progress: Optional[Callable[[DownloadJob], None]] = None
        self.on_job_finished: Optional[Callable[[DownloadJob, bool], None]] = None

        self._worker_threads: List[threading.Thread] = []
        self._journal = None
        self._interrupted = set()
        self._requests = {}
        self._request_keys = set()
        if journal_path is not None:
            try:
                self._journal = QueueJournal(journal_path)
                restored = list(self._journal.restore())
                for job in restored:
                    if not self._reserve(job):
                        raise ValueError("Duplicate saved job")
                    self.pending_queue.append(job)
                self.is_paused = bool(restored)
            except (sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
                if self._journal:
                    self._journal.close()
                    self._journal = None
                self.pending_queue.clear()
                self._requests.clear()
                self._request_keys.clear()
                logging.warning("Queue recovery unavailable (%s). This session is memory-only.", exc)
        self._ensure_workers()

    def _ensure_workers(self):
        """Spawn worker threads up to self.max_workers if not already running."""
        with self.lock:
            current_count = len(self._worker_threads)
            for idx in range(current_count, self.max_workers):
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(idx,),
                    name=f"DownloadWorker-{idx + 1}",
                    daemon=True,
                )
                t.start()
                self._worker_threads.append(t)

    def _worker_loop(self, worker_idx: int = 0):
        while not self.stop_requested:
            job = None
            with self.lock:
                if (
                    not self.stop_requested
                    and not self.is_paused
                    and worker_idx < self.max_workers
                    and len(self.active_jobs) < self.max_workers
                    and self.pending_queue
                ):
                    job = self.pending_queue.popleft()
                    self.active_jobs[job.id] = job
                else:
                    self._wake.wait(timeout=0.5)

            if job:
                try:
                    BUS.publish(EventType.JOB_STARTED, {"job_id": job.id, "url": job.url})
                    self._process_job(job)
                except Exception as exc:
                    logging.exception("Unexpected failure handling job %s", job.id)
                    job.status = "FAILED"
                    job.error_message = str(exc)
                    BUS.publish(EventType.JOB_FAILED, {"id": job.id, "url": job.url,
                                                      "status": "Failed", "error": str(exc)})
                finally:
                    with self.lock:
                        if job.id not in self._interrupted:
                            self._forget([job.id])
                        self._request_keys.discard(self._requests.pop(job.id, None))
                        self.active_jobs.pop(job.id, None)
                        self._on_success.pop(job.id, None)
                        self.completed_jobs.append(job)
                        del self.completed_jobs[:-200]
                        self._close_if_stopped()
                        self._wake.notify_all()

    @staticmethod
    def _notify(callback, *args):
        if callback:
            try:
                callback(*args)
            except Exception:
                logging.exception("Job notification failed")

    def _process_job(self, job: DownloadJob):
        """Execute job and invoke post-download lifecycle hooks."""
        config = self.state.config
        archive_path = (
            self.state.history_manager.archive_path
            if (config.get("use_download_archive", True) and not job.skip_archive)
            else None
        )

        preset_id, _, preset_name = _resolve_preset(job, config)
        effective_target = job.target_dir or config.get("download_dir", DEFAULT_DOWNLOAD_DIR)

        job.status = "STARTING"
        self._notify(self.on_job_started, job, preset_name)
        self._handle_progress(job)
        try:
            free_gb = get_free_disk_space_gb(Path(effective_target))
            if 0 <= free_gb < 1:
                logging.warning("Low disk space in %s (%.1f GB free)", effective_target, free_gb)
            with transfer_config(job, config) as settings:
                success = not job.is_cancelled.is_set() and checked_download(
                    execute_download_job, job, settings, archive_path,
                    self.state.history_manager, self._handle_progress,
                )
        except Exception as exc:
            job.error_message = str(exc)
            job.finish_time = time.time()
            success = False

        with self.lock:
            if job.id in self._interrupted:
                job.status = "INTERRUPTED"
                return
            if job.is_cancelled.is_set() or job.status in ("CANCELLED", "CANCELLING"):
                success = False
                job.status = "CANCELLED"
            else:
                job.status = "COMPLETED" if success else "FAILED"
            on_success = self._on_success.pop(job.id, None)
        if success:
            if not on_success and job.subscription_video_id:
                self._notify(self.state.history_manager.add_archive_entry, "subscription",
                             job.subscription_video_id, job.display_title or "")
            else:
                self._notify(on_success)

        duration = round(job.finish_time - job.start_time, 1) if job.finish_time and job.start_time else 0.0

        if success and job.was_archive_skipped:
            # Archive skip: yt-dlp found this media already recorded; nothing new was produced.
            saved_name = job.saved_filename or job.display_title or Path(job.url).stem
            job.saved_filename = saved_name
            play_sound("notice", enabled=config.get("sound_effects", True))
            send_windows_toast(
                "Already Downloaded",
                f"{saved_name} was skipped (already in archive)",
                enabled=config.get("desktop_notifications", True),
            )
            entry = {
                "id": job.id,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "url": job.url,
                "title": saved_name,
                "saved_filename": saved_name,
                "output_path": job.output_path,
                "preset": preset_name,
                "status": "Skipped",
                "progress": 100.0,
                "duration": f"{duration}s",
                "size": job.saved_filesize_str,
                "target_dir": str(effective_target),
            }
            self.state.history_manager.add_entry({**entry, "retry_options": retry_options(job, preset_id)})
            BUS.publish(EventType.JOB_FINISHED, entry)
        elif success:
            target_path = Path(effective_target)
            # Embed Spotify cover artwork if provided
            if job.spotify_thumbnail:
                try:
                    mp3_target = self._resolve_output_file(job, target_path, exts=(".mp3",))
                    if mp3_target and mp3_target.exists():
                        embed_cover_art_ffmpeg(mp3_target, job.spotify_thumbnail)
                except Exception:
                    pass

            # Fetch synchronized lyrics (.lrc) if enabled
            if config.get("download_lyrics", False):
                try:
                    meta = job.extra_metadata or {}
                    artist = meta.get("artist")
                    title = meta.get("title")
                    if not (artist and title) and job.display_title and " - " in job.display_title:
                        parts = job.display_title.split(" - ", 1)
                        artist = parts[0].strip()
                        title = parts[1].strip()
                    if artist and title:
                        audio_cand = self._resolve_output_file(
                            job, target_path, exts=(".mp3", ".flac", ".m4a", ".opus", ".wav")
                        )
                        if audio_cand and audio_cand.exists():
                            fetch_and_save_lyrics_for_media(
                                audio_cand,
                                artist=artist,
                                track=title,
                                album=meta.get("album"),
                            )
                except Exception:
                    pass

            # Detect saved filename and size
            saved_name = job.saved_filename or job.display_title or Path(job.url).stem
            try:
                final_file = self._resolve_output_file(job, target_path)
                if final_file and final_file.exists():
                    saved_name = final_file.name
                    job.output_path = str(final_file.absolute())
                    b = final_file.stat().st_size
                    if b >= 1024**3:
                        job.saved_filesize_str = f"{b / (1024**3):.2f} GB"
                    elif b >= 1024**2:
                        job.saved_filesize_str = f"{b / (1024**2):.1f} MB"
                    elif b > 0:
                        job.saved_filesize_str = f"{b / 1024:.0f} KB"
            except Exception:
                pass

            job.saved_filename = saved_name
            play_sound("success", enabled=config.get("sound_effects", True))
            send_windows_toast("Download Complete!", f"{saved_name} ({duration}s)", enabled=config.get("desktop_notifications", True))

            entry = {
                "id": job.id,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "url": job.url,
                "title": saved_name,
                "saved_filename": saved_name,
                "output_path": job.output_path,
                "preset": preset_name,
                "status": "Success",
                "progress": 100.0,
                "duration": f"{duration}s",
                "size": job.saved_filesize_str,
                "target_dir": str(effective_target),
            }
            self.state.history_manager.add_entry({**entry, "retry_options": retry_options(job, preset_id)})
            BUS.publish(EventType.JOB_FINISHED, entry)
        else:
            was_cancelled = job.status in ("CANCELLED", "CANCELLING") or job.is_cancelled.is_set()
            if not was_cancelled:
                play_sound("error", enabled=config.get("sound_effects", True))
                send_windows_toast("Download Failed", job.error_message or "Unknown error", enabled=config.get("desktop_notifications", True))

            entry = {
                "id": job.id,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "url": job.url,
                "title": job.display_title or job.saved_filename or "",
                "preset": preset_name,
                "status": "Cancelled" if was_cancelled else "Failed",
                "progress": job.progress_pct,
                "error": job.error_message,
                "target_dir": str(effective_target),
            }
            self.state.history_manager.add_entry({**entry, "retry_options": retry_options(job, preset_id)})
            BUS.publish(
                EventType.JOB_CANCELLED if was_cancelled else EventType.JOB_FAILED,
                entry,
            )

        self._notify(self.on_job_finished, job, success)

    @staticmethod
    def _resolve_output_file(
        job: DownloadJob,
        effective_target: Path,
        exts: Optional[tuple] = None,
    ) -> Optional[Path]:
        """Resolve the output media file produced by this job.

        Only use paths attributed to this job by the engine.
        """
        ext_set = tuple(e.lower() for e in exts) if exts else None

        if job.output_path:
            cand = Path(job.output_path)
            if cand.is_file() and (not ext_set or cand.suffix.lower() in ext_set):
                return cand

        if job.custom_output_template and job.custom_output_template.endswith(".%(ext)s"):
            check_exts = ext_set or (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".flac", ".opus", ".wav")
            for ext in check_exts:
                cand = Path(job.custom_output_template.replace(".%(ext)s", ext))
                if cand.is_file():
                    return cand

        if job.saved_filename:
            cand = effective_target / job.saved_filename
            if cand.is_file() and (not ext_set or cand.suffix.lower() in ext_set):
                return cand

        return None

    def _handle_progress(self, job: DownloadJob):
        BUS.publish(
            EventType.JOB_PROGRESS,
            {
                "job_id": job.id,
                "progress_pct": job.progress_pct,
                "speed_str": job.speed_str,
                "eta_str": job.eta_str,
                "status": job.status,
            },
        )
        self._notify(self.on_job_progress, job)

    def _reserve(self, job: DownloadJob) -> bool:
        # Freeze queue defaults so changing a preset later cannot change a saved request.
        job.preset_override = _resolve_preset(job, self.state.config)[0]
        target = job.target_dir or self.state.config.get("download_dir") or DEFAULT_DOWNLOAD_DIR
        job.target_dir = os.path.abspath(target)
        key = (
            job.url.strip(), job.preset_override, os.path.normcase(job.target_dir),
            job.custom_output_template, job.custom_format_str, job.download_section,
            job.playlist_items, job.force_playlist, job.force_subs, job.sub_lang,
            job.skip_archive, job.referer, tuple(job.headers or ()),
        )
        if job.id in self._requests or key in self._request_keys:
            return False
        self._request_keys.add(key)
        self._requests[job.id] = key
        return True

    def _forget(self, ids):
        if self._journal:
            try:
                self._journal.discard(ids)
            except sqlite3.Error:
                logging.exception("Could not update the recovery queue. Review it before resuming.")

    def enqueue(self, job: DownloadJob, *, on_success: Optional[Callable[[], None]] = None) -> Optional[str]:
        """Reserve a request through completion and save it before waking workers."""
        with self.lock:
            if self.stop_requested:
                return None
            if job.subscription_video_id or job.retry_of:
                for other in (*self.pending_queue, *self.active_jobs.values()):
                    if job.retry_of and other.retry_of == job.retry_of:
                        return None
                    if job.subscription_video_id and other.subscription_video_id == job.subscription_video_id:
                        return None
            if not self._reserve(job):
                return None
            if self._journal:
                if job.headers:
                    logging.warning("Job %s uses custom headers and is session-only.", job.id)
                else:
                    try:
                        self._journal.add(job)
                    except (sqlite3.Error, TypeError, ValueError):
                        logging.exception("Could not save job %s. It is session-only.", job.id)
            if on_success:
                self._on_success[job.id] = on_success
            self.pending_queue.append(job)
            self._wake.notify_all()
        BUS.publish(EventType.JOB_ENQUEUED, {"job_id": job.id, "url": job.url})
        return job.id

    def pause_queue(self):
        """Pause processing of pending tasks."""
        with self.lock:
            self.is_paused = True
        BUS.publish(EventType.JOB_PAUSED, {})

    def resume_queue(self):
        """Resume processing of pending tasks."""
        with self.lock:
            self.is_paused = False
            self._wake.notify_all()
        BUS.publish(EventType.JOB_RESUMED, {})

    def _find_locked(self, target: str, exact: bool = False) -> Optional[DownloadJob]:
        if not target:
            return None
        jobs = list(self.active_jobs.values()) + list(self.pending_queue)
        match = next((j for j in jobs if j.id == target), None)
        if match or exact:
            return match
        if target.isdecimal() and len(target) <= 8 and 1 <= int(target) <= len(jobs):
            return jobs[int(target) - 1]
        matches = [j for j in jobs if j.id.startswith(target)]
        return matches[0] if len(matches) == 1 else None

    def resolve_job(self, target: str) -> Optional[DownloadJob]:
        with self.lock:
            return self._find_locked(target.strip())

    def _cancel_locked(self, job: DownloadJob) -> bool:
        if job.status in ("CANCELLED", "CANCELLING", "COMPLETED", "FAILED"):
            return False
        self._forget([job.id])
        job.is_cancelled.set()
        self._on_success.pop(job.id, None)
        if job.id in self.active_jobs:
            job.status = "CANCELLING"
        else:
            self.pending_queue.remove(job)
            self._request_keys.discard(self._requests.pop(job.id, None))
            job.status = "CANCELLED"
            self.completed_jobs.append(job)
            del self.completed_jobs[:-200]
        return True

    def _finish_cancel(self, job: DownloadJob, active: bool):
        if active:
            # Only the worker publishes an active job's terminal event.
            SUPERVISOR.kill_job_process(job.id)
            return
        preset_id, _, preset_name = _resolve_preset(job, self.state.config)
        entry = {
            "id": job.id, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "url": job.url, "title": job.display_title or "", "preset": preset_name,
            "status": "Cancelled", "progress": 0.0, "error": "",
            "target_dir": str(job.target_dir or self.state.config.get("download_dir", DEFAULT_DOWNLOAD_DIR)),
        }
        self.state.history_manager.add_entry({**entry, "retry_options": retry_options(job, preset_id)})
        BUS.publish(EventType.JOB_CANCELLED, entry)

    def cancel_job(self, target: str, *, exact: bool = False) -> bool:
        with self.lock:
            job = self._find_locked(target.strip(), exact)
            if not job or not self._cancel_locked(job):
                return False
            active = job.id in self.active_jobs
        self._finish_cancel(job, active)
        return True

    def cancel_all(self) -> int:
        with self.lock:
            jobs = list(self.pending_queue) + list(self.active_jobs.values())
            cancelled = [(j, j.id in self.active_jobs) for j in jobs if self._cancel_locked(j)]
        for job, active in cancelled:
            self._finish_cancel(job, active)
        return len(cancelled)

    def shutdown(self, timeout: float = 2.0) -> None:
        """Signal workers to stop, cancel active jobs, reap subprocesses, and join worker threads."""
        active_ids: List[str] = []
        with self.lock:
            self.stop_requested = True
            self._on_success.clear()
            for job in self.active_jobs.values():
                if job.status in ("COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED"):
                    continue
                if self._journal and not job.is_cancelled.is_set() and not job.headers:
                    self._interrupted.add(job.id)
                job.is_cancelled.set()
                active_ids.append(job.id)
            self._wake.notify_all()
            workers = list(self._worker_threads)
        for jid in active_ids:
            SUPERVISOR.kill_job_process(jid)
        SUPERVISOR.reap_all()
        cur = threading.current_thread()
        for t in workers:
            if t.is_alive() and t is not cur:
                t.join(timeout=timeout)
        with self.lock:
            self._close_if_stopped()

    def _close_if_stopped(self):
        if self.stop_requested and self._journal and not self.active_jobs:
            self._journal.close()
            self._journal = None

    def get_active_jobs(self) -> List[DownloadJob]:
        """Return a copy of currently active jobs."""
        with self.lock:
            return list(self.active_jobs.values())

    def get_queued_jobs(self) -> List[DownloadJob]:
        """Return a copy of currently queued/pending jobs."""
        with self.lock:
            return list(self.pending_queue)

    def cancel(self, target: str) -> bool:
        """Alias for cancel_job."""
        return self.cancel_job(target)

    def list_jobs(self) -> Dict[str, List[DownloadJob]]:
        """Return snapshot of active, pending, and recent completed jobs."""
        with self.lock:
            return {
                "active": list(self.active_jobs.values()),
                "pending": list(self.pending_queue),
                "completed": self.completed_jobs[-15:]
            }

    def clear_pending(self) -> int:
        """Clear all pending unstarted jobs from queue."""
        with self.lock:
            count = len(self.pending_queue)
            self._forget([job.id for job in self.pending_queue])
            for job in self.pending_queue:
                self._request_keys.discard(self._requests.pop(job.id, None))
                self._on_success.pop(job.id, None)
            self.pending_queue.clear()
            return count

    def set_max_workers(self, n: int):
        """Update worker concurrency cap and dynamically scale worker pool."""
        n = max(1, min(5, n))
        with self.lock:
            self.max_workers = n
            self._wake.notify_all()
        self.state.set_config("max_concurrent_downloads", n)
        self._ensure_workers()
