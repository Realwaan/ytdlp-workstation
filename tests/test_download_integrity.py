"""Check both yt-dlp execution paths using only loopback and synthetic audio."""

import json
import shutil
import subprocess
import threading
import wave
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ytdlp_workstation.core.config import FFMPEG_EXE
from ytdlp_workstation.core.state import DownloadJob
from ytdlp_workstation.engine import native_engine
from ytdlp_workstation.engine.format_builder import build_native_ytdlp_opts, build_subprocess_command
from ytdlp_workstation.engine.subprocess_engine import run_subprocess_download


@pytest.fixture
def audio_server(tmp_path):
    if not (FFMPEG_EXE.exists() or shutil.which("ffmpeg")):
        pytest.skip("Local FFmpeg required")
    folder = tmp_path / "served"
    folder.mkdir()
    with wave.open(str(folder / "sample.wav"), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\0\0" * 16000 * 3)
    handler = partial(SimpleHTTPRequestHandler, directory=str(folder))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/sample.wav"
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("native", [True, False])
def test_local_clip_does_not_replace_full_recording(audio_server, tmp_path, native):
    folder = tmp_path / "output"
    config = {"preset": 11, "download_dir": str(folder), "use_download_archive": False}
    full = DownloadJob(audio_server)
    clip = DownloadJob(audio_server, download_section="00:00-00:01")
    run = native_engine.execute_download_job if native else run_subprocess_download
    with patch.object(native_engine, "ARIA2C_EXE", tmp_path / "disabled"), \
         patch("ytdlp_workstation.engine.format_builder.ARIA2C_EXE", tmp_path / "disabled"):
        assert run(full, config), full.error_message
        original = Path(full.output_path).read_bytes()
        assert run(clip, config), clip.error_message
    assert clip.output_path != full.output_path
    assert Path(full.output_path).read_bytes() == original
    for job, seconds in [(full, 3), (clip, 1)]:
        with wave.open(job.output_path, "rb") as audio:
            assert audio.getnframes() / audio.getframerate() == pytest.approx(seconds, abs=0.1)
    assert not list(folder.glob("*.part"))


def test_native_logger_keeps_earlier_failures_and_archive_status():
    logger = native_engine._CaptureLogger()
    logger.debug("Old episode has already been recorded in the archive")
    logger.error("HTTP Error 403: Forbidden")
    for i in range(1000):
        logger.debug(f"Downloading fragment {i}")
    logger.error("ERROR: Unable to embed thumbnails using AtomicParsley")
    assert logger.archive_skipped and logger.http_403
    assert not logger.thumbnail_only
    assert logger.last_error == "HTTP Error 403: Forbidden"


def test_backend_part_and_fragment_policy(tmp_path):
    config = {"download_dir": str(tmp_path)}
    job = DownloadJob("https://example.invalid/movie.mp4")
    native, _ = build_native_ytdlp_opts(job, config)
    cli, _ = build_subprocess_command(job, config)
    assert not native["nopart"] and "--part" in cli
    assert not native["skip_unavailable_fragments"] and "--abort-on-unavailable-fragments" in cli


@pytest.mark.parametrize("size", [None, 0])
def test_zero_exit_needs_actual_output(tmp_path, size):
    path = tmp_path / "missing.mp4"
    if size == 0:
        path.touch()
    proc = MagicMock(returncode=0, stdout=iter([f"[download] Destination: {path}"]))
    job = DownloadJob("https://example.invalid/movie.mp4")
    with patch("subprocess.Popen", return_value=proc):
        assert not run_subprocess_download(job, {"download_dir": str(tmp_path)})
    assert job.status == "FAILED"
    assert "non-empty" in job.error_message


def test_final_path_takes_precedence_over_progress_and_partial_playlist_skip(tmp_path):
    output = tmp_path / "final [episode 3].flac"
    output.write_bytes(b"final audio")
    lines = ["[download] Old episode has already been recorded in the archive",
             "[download] Destination: intermediate.webm",
             "WORKSTATION_OUTPUT|" + json.dumps(str(output))]
    proc = MagicMock(returncode=0, stdout=iter(lines))
    job = DownloadJob("https://example.invalid/playlist", force_playlist=True)
    with patch("subprocess.Popen", return_value=proc):
        assert run_subprocess_download(job, {"download_dir": str(tmp_path)})
    assert not job.was_archive_skipped
    assert job.output_path == str(output)

@pytest.mark.parametrize("valid", [False, True])
def test_only_verified_playlists_update_archive(tmp_path, valid):
    from ytdlp_workstation.engine.verification import checked_download, FFPROBE_EXE

    if not FFPROBE_EXE.is_file() and not shutil.which("ffprobe"):
        pytest.skip("Local FFprobe required")
    archive = tmp_path / "archive.txt"
    archive.write_bytes(b"youtube existing\n")
    media = tmp_path / "valid.wav"
    with wave.open(str(media), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\0\0" * 16000)
    invalid = tmp_path / "invalid.mp4"
    invalid.write_bytes(b"this is not a movie")
    job = DownloadJob("https://example.invalid/list")
    history = MagicMock()

    def download(job, config, archive_path, on_progress):
        assert archive_path.read_bytes() == archive.read_bytes()
        with archive_path.open("ab") as stream:
            stream.write(b"youtube new\n")
        job.final_outputs = [str(media)] if valid else [str(invalid), str(media)]
        job.output_path = str(media)
        return True

    def run():
        return checked_download(download, job, {}, archive, history, lambda job: None)

    if valid:
        assert run()
        history.add_archive_entry.assert_called_once_with("youtube", "new")
    else:
        with pytest.raises(ValueError, match="FFprobe"):
            run()
        history.add_archive_entry.assert_not_called()
        assert invalid.read_bytes() == b"this is not a movie"
    assert archive.read_bytes() == b"youtube existing\n"

@pytest.mark.parametrize("native", [True, False])
def test_resume_versioned_direct_media(tmp_path, native):
    from ytdlp_workstation.engine.resume import transfer_config

    if not (FFMPEG_EXE.is_file() or shutil.which("ffmpeg")):
        pytest.skip("Local FFmpeg required")
    source = tmp_path / "sample.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        frames = bytes(range(256)) * 375
        audio.writeframes(frames)
    data = source.read_bytes()
    ranges = []

    class Handler(SimpleHTTPRequestHandler):
        version = '"file-1"'

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", self.version)
            self.end_headers()

        def do_GET(self):
            value = self.headers.get("Range")
            if value:
                ranges.append((value, self.headers.get("If-Range"), self.headers.get("If-Match")))
                offset = int(value.split("=")[1].split("-")[0])
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {offset}-{len(data)-1}/{len(data)}")
            else:
                self.send_response(200)
                offset = 0
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data) - offset))
            self.send_header("ETag", self.version)
            self.end_headers()
            self.wfile.write(data[offset:])

    folder = tmp_path / "out"
    config = {"preset": 11, "download_dir": str(folder), "resume_direct_downloads": True}
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/sample.wav"
            job = DownloadJob(url, preset_override=11)
            with transfer_config(job, config) as first:
                staging = Path(first["_resume"][1])
                staging.mkdir(parents=True)
                partial_file = staging / "sample [sample].wav.part"
                partial_file.write_bytes(data[:4096])
            from ytdlp_workstation.core.retry import retry_job, retry_options
            from ytdlp_workstation.core.state import STATE

            first_retry = DownloadJob(url, retry_of=job.id, preset_override=11)
            retry = retry_job({"id": first_retry.id, "url": url,
                               "retry_options": retry_options(first_retry, 11)}, STATE)
            assert retry.retry_of == first_retry.id and retry.resume_id == job.id
            Handler.version = '"file-2"'
            with transfer_config(retry, config) as changed:
                assert Path(changed["_resume"][1]) != staging
            Handler.version = 'W/"weak"'
            with transfer_config(retry, config) as weak:
                assert "_resume" not in weak
            Handler.version = '"file-1"'
            run = native_engine.execute_download_job if native else run_subprocess_download
            with transfer_config(retry, config) as settings, \
                    patch.object(native_engine, "ARIA2C_EXE", tmp_path / "disabled"):
                assert run(retry, settings), retry.error_message
            # FFmpeg rewrites container metadata. PCM samples must match exactly.
            with wave.open(retry.output_path, "rb") as result:
                assert result.readframes(result.getnframes()) == frames
            assert any(r.startswith("bytes=4096-") and match == tag == Handler.version
                       for r, match, tag in ranges), (ranges, retry.output_path)
            assert not partial_file.exists()
        finally:
            server.shutdown()
            thread.join(timeout=3)
