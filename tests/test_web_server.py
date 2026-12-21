"""
Unit tests for the Local Web Dashboard and REST API telemetry server.
"""

import json
import pytest
import urllib.request
import urllib.error
from unittest.mock import patch

from ytdlp_workstation.core.state import DownloadJob, AppState
from ytdlp_workstation.queue.manager import QueueManager
from ytdlp_workstation.web.server import WorkstationWebServer, get_dashboard_server
from ytdlp_workstation.cli.commands import cmd_dashboard


def test_web_server_lifecycle_and_endpoints():
    state = AppState()
    queue_mgr = QueueManager(state=state, max_workers=1)

    queue_mgr.pause_queue()  # Exercise the API without starting a real download.

    server = WorkstationWebServer(queue_mgr, state=state, port=0)
    started = server.start(open_browser=False)
    assert started is True
    assert server.is_running() is True
    port = server.port

    try:
        # 1. Test GET / serves HTML dashboard
        req_root = urllib.request.Request(f"http://127.0.0.1:{port}/")
        with urllib.request.urlopen(req_root, timeout=3.0) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "YT-DLP WORKSTATION PRO" in html
            assert "Instant Media Extraction" in html

        # 2. Test GET /api/status returns JSON telemetry
        req_status = urllib.request.Request(f"http://127.0.0.1:{port}/api/status")
        with urllib.request.urlopen(req_status, timeout=3.0) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert "active" in data
            assert "queued" in data
            assert "history" in data
            assert "system" in data
            assert "free_disk_gb" in data["system"]

        # 3. Test POST /api/download enqueues job
        dl_payload = json.dumps({"url": "https://www.youtube.com/watch?v=dlweb123", "preset": 9}).encode("utf-8")
        req_dl = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/download",
            data=dl_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_dl, timeout=3.0) as resp:
            assert resp.status == 200
            res_data = json.loads(resp.read().decode("utf-8"))
            assert res_data.get("success") is True
            job_id = res_data.get("job_id")
            assert job_id is not None

        with pytest.raises(urllib.error.HTTPError) as duplicate:
            urllib.request.urlopen(req_dl, timeout=3.0)
        assert duplicate.value.code == 409

        # Verify queued item is visible via /api/status
        with urllib.request.urlopen(req_status, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            total_jobs = len(data["active"]) + len(data["queued"])
            assert total_jobs >= 1
            assert "FLAC" in data["queued"][0]["preset_name"]

        empty_cancel = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/cancel", data=b'{"job_id":"   "}',
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(empty_cancel, timeout=3.0)
        assert error.value.code == 400
        assert queue_mgr.get_queued_jobs()[0].id == job_id

        # 4. Test POST /api/cancel cancels job
        cancel_payload = json.dumps({"job_id": job_id}).encode("utf-8")
        req_cancel = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/cancel",
            data=cancel_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_cancel, timeout=3.0) as resp:
            assert resp.status == 200
            cancel_res = json.loads(resp.read().decode("utf-8"))
            assert cancel_res.get("success") is True

    finally:
        server.stop()
        queue_mgr.shutdown()
        assert server.is_running() is False


def test_cmd_dashboard_launches_server(capsys):
    state = AppState()
    queue_mgr = QueueManager(state=state, max_workers=1)

    try:
        with patch("webbrowser.open") as mock_open:
            cmd_dashboard("dashboard 0", queue_mgr, state=state)
            out = capsys.readouterr().out
            server = get_dashboard_server()
            assert server and server.port > 0
            url = f"http://127.0.0.1:{server.port}"
            assert "Web Dashboard live at" in out and url in out
            mock_open.assert_called_once_with(url)
    finally:
        server = get_dashboard_server()
        if server:
            server.stop()
        queue_mgr.shutdown()


def test_out_of_range_port_fails_without_opening_browser():
    server = WorkstationWebServer(None, state=AppState(), port=65536)
    with patch("webbrowser.open") as mock_open:
        assert not server.start(open_browser=True)
        mock_open.assert_not_called()


def test_retry_keeps_options_private_and_allows_only_one_active_retry(tmp_path):
    from ytdlp_workstation.core.config import ConfigManager
    from ytdlp_workstation.core.history import HistoryManager

    state = AppState(ConfigManager(tmp_path / "cfg.json"),
                     HistoryManager(tmp_path / "log.json", tmp_path / "archive.txt"))
    state.set_config("download_dir", str(tmp_path))
    state.history_manager.add_entry({
        "id": "oldjob01", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "title": "Clip", "status": "Failed", "error": "Incomplete file",
        "target_dir": str(tmp_path / "private-folder"),
        "retry_options": {"version": 1, "preset_id": 9, "download_section": "00:02-00:05"},
    })
    manager = QueueManager(state=state, max_workers=1)
    manager.pause_queue()
    server = WorkstationWebServer(manager, state=state, port=0)
    try:
        assert server.start()
        assert server.port > 0

        def request(action, body=None):
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/{action}",
                data=json.dumps(body).encode() if body else None,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=3) as response:
                return json.load(response)

        status = request("status")
        assert status["system"]["paused"]
        row = status["history"][0]
        assert row["error"] == "Incomplete file" and not row["retrying"]
        assert "retry_options" not in row and "target_dir" not in row
        body = {"job_id": row["id"]}
        first = request("retry", body)
        assert first["success"]
        assert request("status")["history"][0]["retrying"]
        with pytest.raises(urllib.error.HTTPError) as duplicate:
            request("retry", body)
        assert duplicate.value.code == 409
        job, = manager.get_queued_jobs()
        assert job.id == first["job_id"]
        assert job.download_section == "00:02-00:05"
        assert job.preset_override == 9 and job.target_dir.endswith("private-folder")
        assert request("cancel", {"job_id": job.id})["success"]
        assert request("retry", body)["success"]
        assert len(manager.get_queued_jobs()) == 1
    finally:
        server.stop()
        manager.shutdown()
