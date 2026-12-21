"""Regression tests covering core, queue, engine, CLI, and web security fixes."""

import datetime
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from ytdlp_workstation.cli.commands import get_next_rank_number
from ytdlp_workstation.core.config import ConfigManager
from ytdlp_workstation.core.database import DatabaseEngine
from ytdlp_workstation.core.history import HistoryManager
from ytdlp_workstation.core.state import AppState, DownloadJob
from ytdlp_workstation.engine.subprocess_engine import run_subprocess_download
from ytdlp_workstation.queue.manager import QueueManager
from ytdlp_workstation.queue.subscription_scheduler import SubscriptionScheduler
from ytdlp_workstation.utils.system import sanitize_filename
from ytdlp_workstation.web.server import WorkstationWebServer


def test_config_manager_concurrent_thread_safety(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    mgr = ConfigManager(config_path=cfg_path)
    errors = []

    def _worker(idx: int) -> None:
        try:
            for step in range(10):
                mgr.set(f"worker_{idx}", step)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    for i in range(6):
        assert reloaded[f"worker_{i}"] == 9


def test_history_newest_first_search_and_archive_disk_sync(tmp_path: Path):
    hist_file = tmp_path / "history.json"
    arch_file = tmp_path / "archive.txt"
    hm = HistoryManager(history_file=hist_file, archive_file=arch_file)

    hm.add_entry({"id": "1", "url": "https://ex.com/a", "title": "First Upload", "status": "Success"})
    hm.add_entry({"id": "2", "url": "https://ex.com/b", "title": "Second Alpha", "status": "Success"})
    hm.add_entry({"id": "3", "url": "https://ex.com/c", "title": "Third Upload", "status": "Success"})

    entries = hm.get_entries(limit=2)
    assert [e["title"] for e in entries] == ["Third Upload", "Second Alpha"]

    filtered = hm.get_entries(limit=10, search="ALPHA")
    assert [e["title"] for e in filtered] == ["Second Alpha"]

    arch_file.write_text("youtube vid1\n", encoding="utf-8")
    hm2 = HistoryManager(history_file=hist_file, archive_file=arch_file)
    assert hm2.is_archived("vid1") is True
    assert hm2.is_archived("vid_external") is False
    with open(arch_file, "a", encoding="utf-8") as af:
        af.write("youtube vid_external\n")
    assert hm2.is_archived("vid_external") is True


def test_database_vacuum_succeeds_after_writes(tmp_path: Path):
    db = DatabaseEngine(db_path=tmp_path / "vac.db")
    try:
        db.add_archive_entry("youtube", "v1", "Video 1")
        db.log_job({"id": "j1", "url": "https://ex.com/1", "status": "Success"})
        db.vacuum()
        stats = db.get_database_stats()
        assert stats["archived_media_count"] == 1
    finally:
        db.close()


def test_subscription_scheduler_utc_check_and_folder_confinement(tmp_path: Path):
    db = DatabaseEngine(db_path=tmp_path / "sub_utc.db")
    qm = MagicMock()
    state = AppState(config_manager=ConfigManager(tmp_path / "cfg.json"), history_manager=HistoryManager(tmp_path / "h.json", tmp_path / "a.txt"))
    state.set_config("download_dir", str(tmp_path))
    scheduler = SubscriptionScheduler(qm, state=state, db=db, poll_interval_seconds=0.1)

    try:
        # 1. Verify custom_folder path traversal cannot escape download_dir
        mock_proc = MagicMock(returncode=0, stdout=json.dumps({"id": "vid_safe", "title": "Clip"}) + "\n")
        sub = {
            "id": 42,
            "url": "https://youtube.com/@safe",
            "title": "Safe",
            "preset_id": 1,
            "custom_folder": "../../escape_attempt",
        }
        with patch("subprocess.run", return_value=mock_proc):
            added = scheduler.check_subscription(sub)
        assert added == 1
        enqueued_job = qm.enqueue.call_args[0][0]
        Path(enqueued_job.target_dir).resolve().relative_to(tmp_path.resolve())

        # 2. Verify SQLite UTC timestamp (CURRENT_TIMESTAMP) is NOT treated as due immediately
        sub_id = db.add_subscription("https://youtube.com/@recent", "Recent", interval_mins=60)
        db.update_subscription_check_time(sub_id)
        rows = db.list_subscriptions(enabled_only=True)
        recent_sub = next(r for r in rows if r["id"] == sub_id)
        last_dt = datetime.datetime.fromisoformat(str(recent_sub["last_checked_at"]))
        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        assert abs((now_utc - last_dt).total_seconds()) < 30.0
    finally:
        db.close()


def test_subprocess_postprocess_or_error_fails_even_at_99_percent(tmp_path: Path):
    cfg = {"preset": 1, "download_dir": str(tmp_path), "use_download_archive": False}

    class _Proc:
        def __init__(self, lines, returncode=1):
            self.stdout = iter(lines)
            self.returncode = returncode
            self.pid = 99999

        def wait(self):
            pass

        def poll(self):
            return self.returncode

    job_err = DownloadJob(url="https://www.youtube.com/watch?v=123")
    p1 = _Proc(["PROGRESS|P=99.5|D=99MiB|T=100MiB|S=5MiB/s|E=00:00|F=1/1", "ERROR: HTTP 403"])
    with patch("ytdlp_workstation.engine.subprocess_engine.subprocess.Popen", return_value=p1), \
         patch("ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register"):
        assert run_subprocess_download(job_err, cfg) is False
        assert job_err.status == "FAILED"

    job_merger = DownloadJob(url="https://www.youtube.com/watch?v=123")
    p2 = _Proc(["PROGRESS|P=100.0|D=100MiB|T=100MiB|S=5MiB/s|E=00:00|F=1/1", '[Merger] Merging formats into "out.mp4"'])
    with patch("ytdlp_workstation.engine.subprocess_engine.subprocess.Popen", return_value=p2), \
         patch("ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register"):
        assert run_subprocess_download(job_merger, cfg) is False
        assert job_merger.status == "FAILED"


def test_sanitize_filename_windows_reserved_and_rank_digits(tmp_path: Path):
    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename("NUL.mp4") == "_NUL.mp4"
    assert sanitize_filename("COM1") == "_COM1"
    assert sanitize_filename("..") == "Untitled"
    assert sanitize_filename("... ") == "Untitled"
    assert sanitize_filename("bad\x00name.") == "badname"

    (tmp_path / "1.mp4").write_bytes(b"1")
    (tmp_path / "2026_clip.mp4").write_bytes(b"2026")
    assert get_next_rank_number(tmp_path) == 2


def test_web_server_csrf_origin_validation_and_bad_payloads(tmp_path: Path):
    cfg = ConfigManager(tmp_path / "cfg.json")
    hm = HistoryManager(tmp_path / "h.json", tmp_path / "a.txt")
    hm.add_entry({"id": "h1", "url": "https://www.youtube.com/watch?v=abc", "title": "My Video", "status": "Success", "preset": "1080p Full HD"})
    state = AppState(config_manager=cfg, history_manager=hm)
    qm = QueueManager(state=state, max_workers=1)
    srv = WorkstationWebServer(qm, state=state, port=18499)
    assert srv.start(open_browser=False) is True
    port = srv.port

    try:
        # 1. Cross-origin POST blocked (403 Forbidden)
        req_csrf = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/download",
            data=json.dumps({"url": "https://www.youtube.com/watch?v=abc", "preset": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_csrf, timeout=3.0)
            assert False, "Expected HTTP 403 for cross-origin POST"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # 2. Malformed preset rejected cleanly with 400
        req_bad_preset = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/download",
            data=json.dumps({"url": "https://www.youtube.com/watch?v=abc", "preset": "not_an_int"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_bad_preset, timeout=3.0)
            assert False, "Expected HTTP 400 for invalid preset"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # 3. /api/status serves history entries properly
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["history"][0]["status"] == "Success"
            assert data["history"][0]["preset"] == "1080p Full HD"
    finally:
        srv.stop()
        qm.shutdown(timeout=1.0)


def test_subprocess_recovers_from_nonfatal_thumbnail_embed_error(tmp_path: Path):
    cfg = {"preset": 1, "download_dir": str(tmp_path), "use_download_archive": False}
    mp4 = tmp_path / "The Island King Episode 1 [702153031].mp4"
    temp_mp4 = tmp_path / "The Island King Episode 1 [702153031].temp.mp4"
    bogus_jpg = tmp_path / "The Island King Episode 1 [702153031].jpg"

    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
    temp_mp4.write_bytes(b"existing temporary video")
    bogus_jpg.write_bytes(b"An error occurred (InvalidAccessKeyId)")

    class _Proc:
        def __init__(self, lines, returncode=1):
            self.stdout = iter(lines)
            self.returncode = returncode
            self.pid = 88888

        def wait(self):
            pass

        def poll(self):
            return self.returncode

    job = DownloadJob(url="https://www.dramabox.com/video/123")
    lines = [
        f"[download] Destination: {mp4}",
        "PROGRESS|P=100.0|D=17.6MiB|T=17.6MiB|S=5MiB/s|E=00:00|F=1/1",
        "ERROR: Postprocessing: Unable to embed using ffprobe & ffmpeg; Conversion failed!",
    ]
    with patch("ytdlp_workstation.engine.subprocess_engine.subprocess.Popen", return_value=_Proc(lines)), \
         patch("ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register"):
        assert run_subprocess_download(job, cfg) is True
        assert job.status == "COMPLETED"
        assert job.output_path == str(mp4)
        assert mp4.exists()
        assert temp_mp4.read_bytes() == b"existing temporary video"
        assert bogus_jpg.exists()

    # Without an existing non-empty media file on disk, the same error must still fail
    missing_mp4 = tmp_path / "Missing [999].mp4"
    job_missing = DownloadJob(url="https://www.dramabox.com/video/999")
    lines_missing = [
        f"[download] Destination: {missing_mp4}",
        "ERROR: Postprocessing: Unable to embed using ffprobe & ffmpeg; Conversion failed!",
    ]
    with patch("ytdlp_workstation.engine.subprocess_engine.subprocess.Popen", return_value=_Proc(lines_missing)), \
         patch("ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register"):
        assert run_subprocess_download(job_missing, cfg) is False
        assert job_missing.status == "FAILED"


def test_native_engine_recovers_from_nonfatal_thumbnail_embed_exception(tmp_path: Path):
    from ytdlp_workstation.engine.native_engine import execute_download_job

    cfg = {"preset": 1, "download_dir": str(tmp_path), "use_download_archive": False, "rust_hls_turbo": False}
    mp4 = tmp_path / "Native Island [123].mp4"
    temp_mp4 = tmp_path / "Native Island [123].temp.mp4"
    bogus_jpg = tmp_path / "Native Island [123].jpg"

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
            temp_mp4.write_bytes(b"")
            bogus_jpg.write_bytes(b"An error occurred (InvalidAccessKeyId)")
            for hook in self.opts.get("progress_hooks", []):
                hook({"status": "finished", "filename": str(mp4)})
            raise RuntimeError("Postprocessing: Unable to embed using ffprobe & ffmpeg; Conversion failed!")

    job = DownloadJob(url="https://www.dramabox.com/video/456")
    with patch("ytdlp_workstation.engine.native_engine.ARIA2C_EXE", new=tmp_path / "no_aria2c.exe"), \
         patch("ytdlp_workstation.engine.native_engine._load_yt_dlp") as mock_ydlp, \
         patch("ytdlp_workstation.engine.native_engine.run_subprocess_download") as mock_sub:
        mock_ydlp.return_value.YoutubeDL = _FakeYDL
        assert execute_download_job(job, cfg) is True
        mock_sub.assert_not_called()
        assert job.status == "COMPLETED"
        assert job.output_path == str(mp4)
        assert temp_mp4.exists()
        assert bogus_jpg.exists()


def test_subprocess_403_triggers_impersonate_chrome_retry_and_dramabox_referer(tmp_path: Path):
    from ytdlp_workstation.extractors.referer import auto_detect_referer

    url = "https://www.dramabox.com/video/42000036906_The-Island-King/702153031_Episode-1"
    assert auto_detect_referer(url) == "https://www.dramabox.com/"

    cfg = {"preset": 1, "download_dir": str(tmp_path), "use_download_archive": False}
    out_mp4 = tmp_path / "Island King.mp4"

    class _Proc:
        def __init__(self, lines, returncode=0):
            self.stdout = iter(lines)
            self.returncode = returncode
            self.pid = 77777

        def wait(self):
            pass

        def poll(self):
            return self.returncode

    seen_cmds = []

    def _fake_popen(cmd, **kwargs):
        seen_cmds.append(cmd)
        if len(seen_cmds) == 1:
            return _Proc(
                ["ERROR: [generic] 702153031_Episode-1: Unable to download webpage: HTTP Error 403: Forbidden"],
                returncode=1,
            )
        out_mp4.write_bytes(b"OK")
        return _Proc(
            [
                f"[download] Destination: {out_mp4}",
                "PROGRESS|P=100.0|D=17.6MiB|T=17.6MiB|S=8MiB/s|E=00:00|F=1/1",
            ],
            returncode=0,
        )

    job = DownloadJob(url=url)
    with patch("ytdlp_workstation.engine.subprocess_engine.subprocess.Popen", side_effect=_fake_popen), \
         patch("ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register"):
        assert run_subprocess_download(job, cfg) is True
        assert job.status == "COMPLETED"
        assert len(seen_cmds) == 2
        assert "--impersonate" in seen_cmds[1]
        assert "chrome" in seen_cmds[1]
        assert "--downloader" not in seen_cmds[1]
        assert not any(tok.lower().startswith("user-agent:") for tok in seen_cmds[1])
        assert any(tok.lower().startswith("origin:https://www.dramabox.com") for tok in seen_cmds[1])


