"""Tests for Subprocess Engine."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from ytdlp_workstation.core.state import DownloadJob
from ytdlp_workstation.engine.subprocess_engine import run_subprocess_download


def make_config(**overrides):
    cfg = {
        "preset": 1,
        "download_dir": "downloads",
        "use_download_archive": False,
        "codec_preference": "auto",
        "browser_cookies": "none",
        "cookies_file": "none",
        "speed_limit": "none",
        "sponsorblock": False,
        "subtitles_mode": "off",
    }
    cfg.update(overrides)
    return cfg


class _FakeProc:
    """Fake subprocess.Popen for testing."""

    def __init__(self, lines=None, returncode=0, pid=12345):
        self.lines = lines or []
        self.returncode = returncode
        self.pid = pid
        self.stdout = iter(self.lines)
        self.killed = False

    def wait(self):
        pass

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


def test_subprocess_success_with_progress_parsing(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    (tmp_path / "video.mp4").write_bytes(b"video")
    lines = [
        "PROGRESS|P=50.0|D=50MB|T=100MB|S=5.0MB/s|E=00:10|F=2/4",
        "[download] Destination: video.mp4",
    ]

    fake_proc = _FakeProc(lines=lines, returncode=0)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        progress_calls = []
        result = run_subprocess_download(
            job, config, on_progress=lambda j: progress_calls.append(j.progress_pct)
        )

    assert result is True
    assert job.status == "COMPLETED"
    assert job.progress_pct == 100.0
    assert job.saved_filename == "video.mp4"
    assert len(progress_calls) == 2
    assert progress_calls[0] == 50.0
    assert progress_calls[1] == 100.0


def test_subprocess_nonzero_at_99_percent_is_failure(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    lines = ["PROGRESS|P=99.5|D=99MB|T=100MB|S=1.0MB/s|E=00:01|F=1/1"]
    fake_proc = _FakeProc(lines=lines, returncode=1)  # nonzero but >= 99%

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        result = run_subprocess_download(job, config)

    assert result is False
    assert job.status == "FAILED"


def test_subprocess_cancellation_via_is_cancelled(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    lines = ["PROGRESS|P=10.0|D=10MB|T=100MB|S=1.0MB/s|E=01:00|F=1/5"]
    fake_proc = _FakeProc(lines=lines, returncode=0)

    kill_called = []

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.kill_job_process",
        side_effect=lambda jid: kill_called.append(jid),
    ):
        # Simulate cancellation mid-iteration
        job.is_cancelled.set()
        result = run_subprocess_download(job, config)

    assert result is False
    assert job.status == "CANCELLED"
    assert kill_called == [job.id]  # kill_job_process is called with job.id


def test_subprocess_failure_nonzero_returncode(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    lines = ["ERROR: something went wrong"]
    fake_proc = _FakeProc(lines=lines, returncode=1)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        result = run_subprocess_download(job, config)

    assert result is False
    assert job.status == "FAILED"
    assert "something went wrong" in job.error_message


def test_subprocess_exception_sets_failed(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        side_effect=OSError("no such file"),
    ):
        result = run_subprocess_download(job, config)

    assert result is False
    assert job.status == "FAILED"
    assert "no such file" in job.error_message


def test_subprocess_aria2c_progress_parsing(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    (tmp_path / "video.mp4").write_bytes(b"video")
    lines = [
        "[#408b72 15MiB/42MiB(35%) CN:16 DL:12MiB ETA:2s]",
        "[Merger] Merging formats into \"video.mp4\"",
    ]
    fake_proc = _FakeProc(lines=lines, returncode=0)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        progress_snapshots = []
        result = run_subprocess_download(
            job,
            config,
            on_progress=lambda j: progress_snapshots.append((j.status, j.progress_pct, j.speed_str)),
        )

    assert result is True
    assert ("DOWNLOADING", 35.0, "12MiB/s") in progress_snapshots
    assert ("PROCESSING", 100.0, "12MiB/s") in progress_snapshots


def test_fragment_merger_stitches_and_cleans_up(tmp_path, fake_remux):
    from ytdlp_workstation.engine.fragment_merger import (
        find_fragment_groups,
        merge_fragment_group,
    )

    base = "movie [2160p].mp4"
    (tmp_path / base).write_bytes(b"INIT_SEGMENT_")
    (tmp_path / f"{base}.ytdl").write_text("{}", encoding="utf-8")
    (tmp_path / f"{base}-Frag1").write_bytes(b"FRAG1_")
    (tmp_path / f"{base}-Frag2").write_bytes(b"FRAG2")

    groups = find_fragment_groups(tmp_path)
    assert base in groups
    assert len(groups[base]) == 2

    progress_updates = []
    merged = merge_fragment_group(
        directory=tmp_path, base_name=base, frags=groups[base],
        output_title="Clean Movie Title",
        on_progress=lambda j: progress_updates.append((j.status, j.fragment_str)),
    )

    assert merged is not None
    assert merged.name == "Clean Movie Title.mp4"
    assert merged.read_bytes() == b"INIT_SEGMENT_FRAG1_FRAG2"
    assert not (tmp_path / f"{base}-Frag1").exists()
    assert not (tmp_path / f"{base}-Frag2").exists()
    assert not (tmp_path / f"{base}.ytdl").exists()
    assert ("DOWNLOADING", "1/2") in progress_updates
    assert ("DOWNLOADING", "2/2") in progress_updates


def test_find_fragment_groups_ignores_fragments_claimed_by_other_jobs(tmp_path):
    from ytdlp_workstation.engine import fragment_registry
    from ytdlp_workstation.engine.fragment_merger import find_fragment_groups

    base_a = "movie_a.mp4"
    base_b = "movie_b.mp4"
    (tmp_path / f"{base_a}-Frag1").write_bytes(b"A1")
    (tmp_path / f"{base_b}-Frag1").write_bytes(b"B1")

    fragment_registry.claim("job-a", str(tmp_path / base_a))
    fragment_registry.claim("job-b", str(tmp_path / base_b))
    try:
        groups_a = find_fragment_groups(tmp_path, for_job="job-a")
        assert base_a in groups_a
        assert base_b not in groups_a

        groups_b = find_fragment_groups(tmp_path, for_job="job-b")
        assert base_b in groups_b
    finally:
        fragment_registry.release("job-a")
        fragment_registry.release("job-b")


def test_subprocess_merger_line_sets_final_filename(tmp_path):
    """[Merger] output is the post-merge final file — must land in saved_filename."""
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    (tmp_path / "My Video [abc123].mkv").write_bytes(b"movie")
    lines = [
        "[download] Destination: /path/to/video.f137.mp4",
        '[Merger] Merging formats into "My Video [abc123].mkv"',
    ]
    fake_proc = _FakeProc(lines=lines, returncode=0)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        result = run_subprocess_download(job, config)

    assert result is True
    assert job.status == "COMPLETED"
    assert job.saved_filename == "My Video [abc123].mkv"
    assert job.output_path.endswith("My Video [abc123].mkv")


def test_subprocess_extract_audio_sets_final_filename(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    (tmp_path / "song.mp3").write_bytes(b"audio")
    lines = [
        "[ExtractAudio] Destination: song.mp3",
    ]
    fake_proc = _FakeProc(lines=lines, returncode=0)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        result = run_subprocess_download(job, config)

    assert result is True
    assert job.saved_filename == "song.mp3"


def test_subprocess_archive_skip_sets_flag(tmp_path):
    job = DownloadJob(url="https://www.youtube.com/watch?v=123")
    config = make_config(download_dir=str(tmp_path))

    lines = ["[download] My Video has already been recorded in the archive"]
    fake_proc = _FakeProc(lines=lines, returncode=0)

    with patch(
        "ytdlp_workstation.engine.subprocess_engine.subprocess.Popen",
        return_value=fake_proc,
    ), patch(
        "ytdlp_workstation.engine.subprocess_engine.SUPERVISOR.register",
    ):
        result = run_subprocess_download(job, config)

    assert result is True
    assert job.status == "COMPLETED"
    assert job.was_archive_skipped is True


