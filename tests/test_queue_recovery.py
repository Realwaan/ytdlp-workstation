"""Crash recovery and duplicate protection with isolated local queues."""

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

from ytdlp_workstation.core.config import ConfigManager
from ytdlp_workstation.core.history import HistoryManager
from ytdlp_workstation.core.state import AppState, DownloadJob
from ytdlp_workstation.queue.manager import QueueManager

URL = "https://example.invalid/recording"


@contextmanager
def opened(folder):
    state = AppState(ConfigManager(folder / "config.json"),
                     HistoryManager(folder / "history.json", folder / "archive.txt"))
    state.config_manager.update({"sound_effects": False, "desktop_notifications": False,
                                 "download_dir": str(folder), "preset": 1})
    manager = QueueManager(1, state, journal_path=folder / "queue.sqlite3")
    try:
        yield manager
    finally:
        manager.shutdown()


def test_crashed_process_restores_active_and_pending_in_order(tmp_path):
    child = """
import os, sys, threading
from pathlib import Path
from unittest.mock import patch
from ytdlp_workstation.queue.manager import QueueManager
from ytdlp_workstation.core.state import DownloadJob
started = threading.Event()
def block(*args, **kwargs):
    started.set()
    threading.Event().wait(15)
with patch("ytdlp_workstation.queue.manager.execute_download_job", block):
    q = QueueManager(1, journal_path=Path(sys.argv[1]))
    q.enqueue(DownloadJob("https://example.invalid/first", id="first", preset_override=9))
    q.enqueue(DownloadJob("https://example.invalid/next", id="next", download_section="00:02-00:05"))
    assert started.wait(5)
    os._exit(17)
"""
    env = dict(os.environ, YTDLP_WS_DATA_DIR=str(tmp_path / "data"),
               YTDLP_WS_DOWNLOAD_DIR=str(tmp_path / "out"))
    proc = subprocess.run([sys.executable, "-c", child, str(tmp_path / "queue.sqlite3")],
                          env=env, timeout=20)
    assert proc.returncode == 17
    with opened(tmp_path) as queue:
        assert queue.is_paused
        first, second = queue.get_queued_jobs()
        assert (first.id, second.id) == ("first", "next")
        assert first.preset_override == 9 and second.download_section == "00:02-00:05"
        assert not first.is_cancelled.is_set()
        assert queue.cancel_job("first")
    with opened(tmp_path) as queue:
        assert [job.id for job in queue.get_queued_jobs()] == ["next"]
        assert queue.clear_pending() == 1
    with opened(tmp_path) as queue:
        assert not queue.get_queued_jobs() and not queue.is_paused


def test_concurrent_duplicates_keep_distinct_requests(tmp_path):
    with opened(tmp_path) as queue:
        queue.pause_queue()
        with ThreadPoolExecutor(8) as pool:
            ids = list(pool.map(lambda _: queue.enqueue(DownloadJob(URL)), range(20)))
        assert sum(bool(jid) for jid in ids) == 1
        assert queue.enqueue(DownloadJob(URL, download_section="00:00-00:01"))
        assert queue.enqueue(DownloadJob(URL, preset_override=9))
        assert queue.enqueue(DownloadJob(URL, target_dir=str(tmp_path / "elsewhere")))
        assert queue.enqueue(DownloadJob(URL, headers=["Authorization: private-secret"]))
        assert queue.cancel_job(next(jid for jid in ids if jid))
        assert queue.enqueue(DownloadJob(URL))
        with opened(tmp_path) as second:
            assert not second.get_queued_jobs()
    assert b"private-secret" not in (tmp_path / "queue.sqlite3").read_bytes()
    with opened(tmp_path) as queue:
        assert len(queue.get_queued_jobs()) == 4
        assert not queue.enqueue(DownloadJob(URL))


def test_exit_restores_active_subscription_and_success_releases_it(tmp_path):
    started = threading.Event()

    def wait(job, *args, **kwargs):
        started.set()
        job.is_cancelled.wait(5)
        return False

    with patch("ytdlp_workstation.queue.manager.execute_download_job", wait), opened(tmp_path) as queue:
        assert queue.enqueue(DownloadJob(URL, subscription_video_id="video123"))
        assert started.wait(3)
        assert not queue.enqueue(DownloadJob(URL))
    with patch("ytdlp_workstation.queue.manager.execute_download_job", return_value=True), opened(tmp_path) as queue:
        assert queue.is_paused
        queue.state.set_config("verify_media", False)  # This mock only returns a status
        with patch.object(queue.state.history_manager, "add_archive_entry") as archive:
            queue.resume_queue()
            with queue._wake:
                assert queue._wake.wait_for(lambda: queue.completed_jobs, timeout=5)
            archive.assert_called_once_with("subscription", "video123", "")
    with opened(tmp_path) as queue:
        assert not queue.get_queued_jobs()
