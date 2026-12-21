"""Local regression cases for the December workstation audit."""

import json
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ytdlp_workstation.cli import clipboard, command_dispatcher
from ytdlp_workstation.core.config import ConfigManager, FFMPEG_EXE
from ytdlp_workstation.core.database import DatabaseEngine
from ytdlp_workstation.core.events import BUS, EventType
from ytdlp_workstation.core.history import HistoryManager
from ytdlp_workstation.core.presets import PRESETS
from ytdlp_workstation.core.retry import retry_job
from ytdlp_workstation.core.state import AppState, DownloadJob
from ytdlp_workstation.engine import fragment_registry, hls_turbo, native_engine
from ytdlp_workstation.engine.format_builder import build_native_ytdlp_opts, build_subprocess_command
from ytdlp_workstation.engine.fragment_merger import find_fragment_groups, merge_fragment_group
from ytdlp_workstation.engine.rust_accel import force_python_fallback
from ytdlp_workstation.engine.subprocess_engine import run_subprocess_download
from ytdlp_workstation.extractors.no_watermark import resolve_no_watermark_media
from ytdlp_workstation.queue.manager import QueueManager
from ytdlp_workstation.queue.subscription_scheduler import SubscriptionScheduler
from ytdlp_workstation.utils.system import cleanup_orphaned_fragments

URL = "https://example.invalid/video"


@pytest.fixture
def queue(tmp_path):
    state = AppState(ConfigManager(tmp_path / "config.json"),
                     HistoryManager(tmp_path / "history.json", tmp_path / "archive.txt"))
    state.config_manager.update({"sound_effects": False, "desktop_notifications": False,
                                 "download_dir": str(tmp_path), "rust_hls_turbo": False})
    manager = QueueManager(max_workers=1, state=state)
    manager.pause_queue()
    try:
        yield manager
    finally:
        manager.shutdown()


def wait_for_jobs(queue, count):
    with queue._wake:
        assert queue._wake.wait_for(lambda: len(queue.completed_jobs) >= count, timeout=5)


def test_cleanup_requires_numeric_suffix_and_ownership(tmp_path):
    names = ("Trip-Fragments.mp4", "old.mp4-Frag1", "other.mp4-Frag1", "owned.mp4-Frag2.part")
    for name in names:
        (tmp_path / name).write_bytes(b"keep")
    fragment_registry.claim("owner", str(tmp_path / "owned.mp4"))
    fragment_registry.claim("other", str(tmp_path / "other.mp4"))
    try:
        cleanup_orphaned_fragments(tmp_path, for_job="owner")
        assert not (tmp_path / names[-1]).exists()
        assert all((tmp_path / name).read_bytes() == b"keep" for name in names[:-1])
    finally:
        fragment_registry.release("owner")
        fragment_registry.release("other")


def test_failed_job_does_not_consume_stray_fragments(tmp_path):
    stray = tmp_path / "old.mp4-Frag1"
    stray.write_bytes(b"not media")
    proc = MagicMock(returncode=1, stdout=iter(["ERROR: Download failed"]))
    with patch("subprocess.Popen", return_value=proc), patch("subprocess.run") as remux:
        job = DownloadJob(URL, target_dir=str(tmp_path))
        assert not run_subprocess_download(job, {})
        remux.assert_not_called()
    assert job.status == "FAILED"
    assert stray.read_bytes() == b"not media"


def test_failed_remux_preserves_original_and_recovery_inputs(tmp_path):
    for name in ("film.mp4", "film.mp4.ytdl", "film.mp4-Frag1", "original.mp4"):
        (tmp_path / name).write_bytes(name.encode())
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    job = DownloadJob(URL)
    with patch("subprocess.run", return_value=MagicMock(returncode=1)):
        assert merge_fragment_group(tmp_path, "film.mp4", find_fragment_groups(tmp_path)["film.mp4"],
                                    "original.mp4", job) is None
    assert job.status == "FAILED"
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_hls_collisions_preserve_all_outputs(tmp_path, fake_remux):
    barrier = threading.Barrier(2, timeout=5)

    def download(url, path, *args):
        Path(path).write_bytes(url.encode())
        barrier.wait()
        return "ok", len(url), 0, 0

    def run(n):
        job = DownloadJob(f"{URL}/{n}.m3u8", display_title="Movie")
        assert hls_turbo.run_hls_turbo_download(job, {"download_dir": str(tmp_path)})
        return Path(job.output_path).read_bytes()

    with patch.object(hls_turbo, "is_rust_enabled", return_value=True), \
         patch.object(hls_turbo, "rust_core") as rust, ThreadPoolExecutor(2) as pool:
        rust.download_hls_stream.side_effect = download
        assert list(pool.map(run, [1, 2])) == [f"{URL}/{n}.m3u8".encode() for n in (1, 2)]
        list(pool.map(run, [1, 1]))
    assert len(list(tmp_path.glob("*.mp4"))) == 4
    assert not list(tmp_path.glob(".hls-*"))


@pytest.mark.parametrize("base", ["recovered.m4a", "recovered.m4a.part"])
def test_real_ffmpeg_fragment_recovery(tmp_path, base):
    ffmpeg = str(FFMPEG_EXE) if FFMPEG_EXE.is_file() else shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg unavailable")
    source = tmp_path / "tone.m4a"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.25",
                    "-c:a", "aac", str(source)], check=True)
    data = source.read_bytes()
    for i, part in enumerate((data[:512], data[512:]), 1):
        (tmp_path / f"{base}-Frag{i}").write_bytes(part)
    fragment_registry.claim("downloading", str(tmp_path / "recovered.m4a"))
    try:
        assert base not in find_fragment_groups(tmp_path)
    finally:
        fragment_registry.release("downloading")
    result = merge_fragment_group(tmp_path, base, find_fragment_groups(tmp_path)[base])
    assert result == tmp_path / "recovered.m4a"
    subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(result),
                    "-map", "0:a:0", "-f", "null", "-"], check=True)


def test_worker_recovers_after_bad_target_and_callback_failure(queue, tmp_path):
    queue.state.set_config("verify_media", False)  # Synthetic progress hook only
    bad = tmp_path / "not-a-directory"
    bad.touch()
    queue.on_job_started = MagicMock(side_effect=RuntimeError("bad renderer"))
    queue.on_job_finished = MagicMock(side_effect=RuntimeError("bad renderer"))
    queue.enqueue(DownloadJob(URL, target_dir=str(bad)))
    queue.enqueue(DownloadJob(URL))
    with patch.object(native_engine, "ARIA2C_EXE", tmp_path / "missing"), \
         patch.object(native_engine, "_load_yt_dlp") as loader:
        def finish(urls):
            path = tmp_path / "downloaded.mp4"
            path.write_bytes(b"video")
            hook = loader.return_value.YoutubeDL.call_args.args[0]["progress_hooks"][0]
            hook({"status": "finished", "filename": str(path)})
            return 0

        loader.return_value.YoutubeDL.return_value.__enter__.return_value.download.side_effect = finish
        queue.resume_queue()
        wait_for_jobs(queue, 2)
    assert [j.status for j in queue.completed_jobs] == ["FAILED", "COMPLETED"]
    assert not queue.get_active_jobs() and queue._worker_threads[0].is_alive()


def test_subscription_retries_and_stable_ids(queue, tmp_path):
    queue.state.set_config("verify_media", False)  # Synthetic engine result
    db = DatabaseEngine(tmp_path / "channels.db")
    try:
        first = db.add_subscription(URL)
        db.add_subscription(URL + "/other")
        assert db.add_subscription(URL) == first
        sub = db.list_subscriptions()[0]
        scheduler = SubscriptionScheduler(queue, state=queue.state, db=db)
        feed = MagicMock(returncode=0, stdout=json.dumps({"id": "item1", "url": URL}))
        with patch("subprocess.run", return_value=feed), \
             patch("ytdlp_workstation.queue.manager.execute_download_job", side_effect=[False, True]):
            assert scheduler.check_subscription(sub) == 1
            assert scheduler.check_subscription(sub) == 0
            queue.clear_pending()
            assert scheduler.check_subscription(sub) == 1
            queue.cancel_all()
            assert scheduler.check_subscription(sub) == 1
            queue.resume_queue()
            wait_for_jobs(queue, 2)
            assert not db.is_archived("item1")
            assert scheduler.check_subscription(sub) == 1
            wait_for_jobs(queue, 3)
            assert db.is_archived("item1")
            assert scheduler.check_subscription(sub) == 0
    finally:
        db.close()


def test_active_cancel_publishes_once_and_rejects_ambiguous_targets(queue):
    events = []
    started = threading.Event()

    def run(job, *args, **kwargs):
        started.set()
        job.is_cancelled.wait(3)
        return False

    queue.enqueue(DownloadJob(URL, id="aaa11111"))
    queue.enqueue(DownloadJob(URL + "/second", id="aaa22222"))
    assert not queue.cancel_job("   ")
    assert not queue.cancel_job("aaa")
    assert not queue.cancel_job("1", exact=True)
    BUS.subscribe(EventType.JOB_CANCELLED, events.append)
    try:
        with patch("ytdlp_workstation.queue.manager.execute_download_job", side_effect=run):
            queue.resume_queue()
            assert started.wait(3)
            queue.pause_queue()
            assert queue.cancel_job("aaa11111", exact=True)
            wait_for_jobs(queue, 1)
        assert [event.data["status"] for event in events] == ["Cancelled"]
    finally:
        BUS.unsubscribe(EventType.JOB_CANCELLED, events.append)


@pytest.mark.parametrize("choice, lookups", [("n", 0), ("y", 1)])
def test_clipboard_resolves_only_after_confirmation(queue, choice, lookups):
    state = queue.state
    state.config_manager.update({"clipboard_mode": "prompt", "ask_quality_each_time": False})
    url = "https://www.tiktok.com/@demo/video/123456789?share=example"
    state.seen_clipboard.clear()
    order = []

    def respond(*args, **kwargs):
        order.append("prompt")
        return choice

    with patch.object(clipboard, "get_clipboard_text", side_effect=["", url]), \
         patch.object(clipboard.time, "sleep", side_effect=lambda _: setattr(state, "stop_requested", True)), \
         patch.object(clipboard.inbox, "post", side_effect=lambda fn, *args: fn(*args)), \
         patch.object(clipboard, "read_single_choice", side_effect=respond), \
         patch.object(clipboard, "resolve_no_watermark_media", side_effect=lambda _: order.append("lookup")):
        clipboard.clipboard_watcher_thread(queue, state)
    assert order == ["prompt"] + ["lookup"] * lookups
    assert len(queue.get_queued_jobs()) == lookups
    with patch("ytdlp_workstation.extractors.no_watermark.resolve_tiktok_clean") as lookup:
        assert resolve_no_watermark_media(URL + "?host=tiktok.com") is None
        lookup.assert_not_called()


@pytest.mark.parametrize("preset", range(7, 12))
def test_audio_presets_match_in_both_backends(tmp_path, preset):
    job = DownloadJob(URL, preset_override=preset, force_audio=True, target_dir=str(tmp_path))
    opts, name = build_native_ytdlp_opts(job, {})
    cmd, cli_name = build_subprocess_command(job, {})
    spec = PRESETS[preset]
    assert cli_name == name == spec["name"]
    assert opts["postprocessors"][0]["preferredcodec"] == cmd[cmd.index("--audio-format") + 1] == spec["audio_format"]
    assert cmd[cmd.index("-f") + 1] == spec["format"]
    assert all(flag in cmd for flag in spec["extra_args"])


def test_native_trim_and_retry_round_trip(queue, tmp_path):
    job = DownloadJob(URL, download_section="01:00-02:00", preset_override=4, target_dir=str(tmp_path),
                      custom_output_template=str(tmp_path / "clip.%(ext)s"), headers=["secret"])
    archive = tmp_path / "archive.txt"
    opts, _ = build_native_ytdlp_opts(job, {}, archive)
    cmd, _ = build_subprocess_command(job, {}, archive)
    assert "download_archive" not in opts and "--download-archive" not in cmd
    ranges = list(opts["download_ranges"]({"duration": 600}, MagicMock()))
    assert (ranges[0]["start_time"], ranges[0]["end_time"]) == (60, 120)
    with patch("ytdlp_workstation.queue.manager.execute_download_job", return_value=False):
        queue._process_job(job)
    entry = queue.state.history_manager.get_entries(1)[0]
    db = DatabaseEngine(tmp_path / "retry.db")
    try:
        db.log_job(entry)
        restored = retry_job(db.get_history(1)[0], queue.state)
        assert restored.preset_override == 4
        assert restored.target_dir == str(tmp_path)
        assert restored.custom_output_template == job.custom_output_template
        assert restored.download_section == job.download_section
        assert restored.headers is None
    finally:
        db.close()


def test_archive_interleaved_writes_and_partial_tail(tmp_path):
    with force_python_fallback():
        path = tmp_path / "archive.txt"
        hm = HistoryManager(tmp_path / "history.json", path)
        path.write_bytes(b"youtube external\n")
        hm.add_archive_entry("subscription", "local")
        assert hm.is_archived("external") and hm.is_archived("local")
        with path.open("ab") as f:
            f.write(b"youtube frag")
        assert not hm.is_archived("frag")
        with path.open("ab") as f:
            f.write(b"ment\n")
        assert hm.is_archived("fragment")


def test_live_settings_and_output_identity(queue, tmp_path):
    with patch.object(command_dispatcher, "ask_text", side_effect=["9", "3"]):
        command_dispatcher.handle_user_command("settings", queue, state=queue.state)
    assert queue.max_workers == queue.state.config["max_concurrent_downloads"] == 3
    (tmp_path / "unrelated.mp3").touch()
    assert queue._resolve_output_file(DownloadJob(URL), tmp_path) is None

def test_native_postprocessor_updates_final_path(queue, tmp_path):
    import wave

    final = tmp_path / "album" / "converted.wav"
    final.parent.mkdir()
    with wave.open(str(final), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\0\0" * 16000)

    def download(urls):
        options = loader.return_value.YoutubeDL.call_args.args[0]
        options["progress_hooks"][0]({"status": "finished", "filename": str(tmp_path / "source.webm")})
        options["postprocessor_hooks"][0]({"status": "finished", "info_dict": {"filepath": str(final)}})
        return 0

    with patch.object(native_engine, "ARIA2C_EXE", tmp_path / "missing"), \
         patch.object(native_engine, "_load_yt_dlp") as loader:
        loader.return_value.YoutubeDL.return_value.__enter__.return_value.download.side_effect = download
        queue._process_job(DownloadJob(URL, preset_override=11))
    entry = queue.state.history_manager.get_entries(1)[0]
    assert entry["output_path"] == str(final)
    assert entry["saved_filename"] == final.name


def test_subtitle_listing_is_distinct_from_subscriptions(queue):
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    with patch("subprocess.run") as run:
        command_dispatcher.handle_user_command("subs list " + url, queue, state=queue.state)
    assert run.call_args.args[0][-3:] == ["--list-subs", "--", url]


def test_startup_only_announces_recovery(queue, tmp_path, capsys):
    from ytdlp_workstation.cli import repl

    (tmp_path / "old.mp4-Frag1").write_bytes(b"keep")
    queue.state.stop_requested = True
    with patch.object(repl, "check_for_updates_background"), patch.object(repl, "print_banner"), \
         patch.object(repl.threading, "Thread") as thread:
        repl.run_repl(queue, queue.state)
    assert [c.kwargs["name"] for c in thread.call_args_list] == ["ClipboardWatcher"]
    assert "merge" in capsys.readouterr().out
    assert (tmp_path / "old.mp4-Frag1").read_bytes() == b"keep"

def test_failed_hls_remux_never_publishes_raw_bytes(queue, tmp_path):
    def download(url, path, *args):
        Path(path).write_bytes(b"corrupt")
        return "ok", 7, 0, 0

    with patch.object(hls_turbo, "is_rust_enabled", return_value=True), \
         patch.object(hls_turbo, "rust_core") as rust, \
         patch("subprocess.run", return_value=MagicMock(returncode=1)):
        rust.download_hls_stream.side_effect = download
        job = DownloadJob(URL + "/test.m3u8", display_title="Failed")
        assert hls_turbo.run_hls_turbo_download(job, queue.state.config) is None
    assert job.status != "COMPLETED"
    assert not list(tmp_path.glob("*.mp4"))
    assert not list(tmp_path.glob(".hls-*"))


def test_legacy_database_upgrade_preserves_existing_job(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE download_jobs (id TEXT PRIMARY KEY, url TEXT, status TEXT, created_at TEXT)")
    conn.execute("INSERT INTO download_jobs VALUES ('old', ?, 'Failed', '2026-01-10')", (URL,))
    conn.commit()
    conn.close()
    db = DatabaseEngine(path)
    try:
        old = db.get_history()[0]
        assert old["url"] == URL
        assert old["retry_options"] == {}
        assert old["output_path"] is None
    finally:
        db.close()
