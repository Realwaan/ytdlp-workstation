"""
Local Web Dashboard & REST API server.
Provides a modern glassmorphic web interface to monitor downloads, manage queues,
and trigger new media jobs from any web browser on the local machine.
"""

__all__ = ["start_dashboard_server", "get_dashboard_server", "WorkstationWebServer"]

import os
import sys
import json
import socket
import logging
import threading
import urllib.parse
from pathlib import Path
from http import HTTPStatus
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from typing import Optional, Dict, Any, List

from ..core.state import DownloadJob, AppState, resolve_state
from ..core.presets import PRESETS
from ..core.retry import retry_job
from ..engine.format_builder import _resolve_preset
from ..core.database import DB
from ..engine.rust_accel import RUST_CORE_VERSION, is_rust_enabled
from ..utils.system import get_free_disk_space_gb, open_file_or_folder, reveal_in_file_manager
from ..extractors.url_detector import clean_url, is_valid_media_url

logger = logging.getLogger("ytdlp_workstation.web")

# Cache the singleton web server instance
GLOBAL_WEB_SERVER: Optional["WorkstationWebServer"] = None

HTML_PAGE = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """Handles REST API requests and serves the workstation dashboard."""

    def log_message(self, format, *args):
        # Silence default stderr logging to keep terminal output clean
        pass

    @property
    def server_instance(self) -> "WorkstationWebServer":
        return getattr(self.server, "workstation_instance")

    def _is_allowed_origin(self) -> bool:
        """Allow same-machine loopback requests only (prevents localhost CSRF)."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host:
            host_only = host.split(":", 1)[0]
            if host_only not in ("127.0.0.1", "localhost", "[::1]"):
                return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed = urllib.parse.urlparse(origin)
            if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return False
        return True

    def _send_json_response(self, data: Any, status: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        origin = (self.headers.get("Origin") or "").strip()
        if origin and self._is_allowed_origin():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self._is_allowed_origin():
            self.send_error(403, "Forbidden Origin")
            return
        self.send_response(204)
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/status":
            ws = self.server_instance
            state = ws.state
            queue_mgr = ws.queue_mgr

            jobs = queue_mgr.list_jobs()
            retrying = {j.retry_of for j in jobs["active"] + jobs["pending"] if j.retry_of}
            active_list: List[Dict[str, Any]] = []
            for j in jobs["active"]:
                _, _, p_name = _resolve_preset(j, state.config)
                active_list.append({
                    "id": j.id,
                    "url": j.url,
                    "title": j.display_title or j.saved_filename or j.url,
                    "status": j.status,
                    "progress": j.progress_pct,
                    "speed_str": j.speed_str,
                    "eta_str": j.eta_str,
                    "downloaded_str": j.downloaded_str,
                    "total_str": j.total_str,
                    "preset_name": p_name,
                })

            queued_list: List[Dict[str, Any]] = []
            for j in jobs["pending"]:
                _, _, p_name = _resolve_preset(j, state.config)
                queued_list.append({
                    "id": j.id,
                    "url": j.url,
                    "title": j.display_title or j.url,
                    "preset_name": p_name,
                })

            history_items = state.history_manager.get_entries(limit=15) or DB.get_history(limit=15)

            # Only expose display fields. Retry templates stay in the workstation.
            fields = ("id", "title", "url", "status", "preset", "size", "duration", "error", "timestamp")
            history = [
                {**{key: item[key] for key in fields if key in item},
                 "retrying": str(item.get("id")) in retrying}
                for item in history_items
            ]
            system_info = {
                "paused": queue_mgr.is_paused,
                "free_disk_gb": get_free_disk_space_gb(Path(state.config.get("download_dir", "."))),
                "max_workers": queue_mgr.max_workers,
                "loudness_norm": state.config.get("audio_loudness_norm", False),
                "lyrics": state.config.get("download_lyrics", False),
                "rust_core": is_rust_enabled(),
                "rust_version": RUST_CORE_VERSION,
                "rust_hls_turbo": bool(state.config.get("rust_hls_turbo", True)),
            }

            self._send_json_response({
                "active": active_list,
                "queued": queued_list,
                "history": history,
                "system": system_info,
            })
            return

        self.send_error(404, "Not Found")

    def do_POST(self):
        if not self._is_allowed_origin():
            self._send_json_response({"success": False, "error": "Forbidden origin"}, status=403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            self._send_json_response({"success": False, "error": "Invalid Content-Length"}, status=400)
            return

        if content_length < 0 or content_length > 65536:
            self._send_json_response({"success": False, "error": "Request body too large"}, status=413)
            return

        raw_body = self.rfile.read(content_length).decode("utf-8", errors="replace") if content_length > 0 else "{}"

        try:
            payload = json.loads(raw_body)
        except Exception:
            self._send_json_response({"success": False, "error": "Malformed JSON body"}, status=400)
            return

        if not isinstance(payload, dict):
            self._send_json_response({"success": False, "error": "JSON object expected"}, status=400)
            return

        ws = self.server_instance

        if path == "/api/download":
            raw_url = payload.get("url", "")
            url = clean_url(str(raw_url).strip())
            try:
                preset_id = int(payload.get("preset", 1))
            except (ValueError, TypeError):
                self._send_json_response({"success": False, "error": "Invalid preset ID"}, status=400)
                return

            if preset_id not in PRESETS:
                self._send_json_response({"success": False, "error": "Unknown preset ID"}, status=400)
                return

            if not url or not is_valid_media_url(url):
                self._send_json_response({"success": False, "error": "Invalid media URL"}, status=400)
                return

            force_audio = preset_id in (7, 8, 9, 10, 11)
            job = DownloadJob(
                url=url,
                preset_override=preset_id,
                force_audio=force_audio,
            )
            if not ws.queue_mgr.enqueue(job):
                stopping = ws.queue_mgr.stop_requested
                reason = "Queue is stopping" if stopping else "Already queued or downloading"
                self._send_json_response({"success": False, "error": reason}, status=503 if stopping else 409)
                return
            self._send_json_response({"success": True, "job_id": job.id})
            return

        if path == "/api/cancel":
            job_id = payload.get("job_id")
            if not isinstance(job_id, str) or not job_id.strip():
                self._send_json_response({"success": False, "error": "Missing job_id"}, status=400)
                return

            res = ws.queue_mgr.cancel_job(job_id, exact=True)
            self._send_json_response({"success": res})
            return

        if path == "/api/retry":
            job_id = payload.get("job_id")
            if not isinstance(job_id, str) or not job_id.strip():
                self._send_json_response({"success": False, "error": "Missing job_id"}, status=400)
                return

            items = ws.state.history_manager.get_entries(limit=50) or DB.get_history(limit=50)
            target = next((item for item in items if str(item.get("id")) == str(job_id) or str(item.get("url")) == str(job_id)), None)
            if target and target.get("url"):
                new_job = retry_job(target, ws.state)
                if not ws.queue_mgr.enqueue(new_job):
                    self._send_json_response(
                        {"success": False, "error": "Retry already queued or queue stopping"}, status=409
                    )
                    return
                self._send_json_response({"success": True, "job_id": new_job.id})
                return

            self._send_json_response({"success": False, "error": "Job not found in history"}, status=404)
            return

        self.send_error(404, "Not Found")


class WorkstationWebServer:
    """Threaded HTTP Server for the local workstation dashboard."""

    def __init__(self, queue_mgr, state: Optional[AppState] = None, port: int = 8484):
        self.queue_mgr = queue_mgr
        self.state = resolve_state(state)
        self.port = port
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self._running = False

    def is_running(self) -> bool:
        return self._running and self.server is not None

    def start(self, open_browser: bool = False) -> bool:
        if self.is_running():
            if open_browser:
                import webbrowser
                webbrowser.open(f"http://127.0.0.1:{self.port}")
            return True

        if not isinstance(self.port, int) or not 0 <= self.port <= 65535:
            logger.error("Invalid dashboard port %r", self.port)
            return False
        # Zero requests a free port from the OS. Never fall back to ports 1 or 2.
        ports = (0,) if self.port == 0 else range(self.port, min(self.port + 3, 65536))
        for candidate_port in ports:
            try:
                server = ThreadingHTTPServer(("127.0.0.1", candidate_port), DashboardRequestHandler)
                setattr(server, "workstation_instance", self)
                self.server = server
                self.port = server.server_port
                break
            except OSError:
                continue

        if not self.server:
            logger.error("Could not bind workstation web server to local port.")
            return False

        self._running = True
        self.thread = threading.Thread(target=self._run_server, daemon=True, name="WebDashboardServer")
        self.thread.start()

        if open_browser:
            import webbrowser
            webbrowser.open(f"http://127.0.0.1:{self.port}")

        return True

    def _run_server(self):
        try:
            self.server.serve_forever()
        except Exception:
            pass
        finally:
            self._running = False

    def stop(self):
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        self._running = False


def start_dashboard_server(queue_mgr, state: Optional[AppState] = None, port: int = 8484, open_browser: bool = True) -> WorkstationWebServer:
    """Start or retrieve the singleton workstation dashboard web server."""
    global GLOBAL_WEB_SERVER
    if GLOBAL_WEB_SERVER is None or not GLOBAL_WEB_SERVER.is_running():
        GLOBAL_WEB_SERVER = WorkstationWebServer(queue_mgr, state=state, port=port)
        GLOBAL_WEB_SERVER.start(open_browser=open_browser)
    elif open_browser:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{GLOBAL_WEB_SERVER.port}")
    return GLOBAL_WEB_SERVER


def get_dashboard_server() -> Optional[WorkstationWebServer]:
    """Retrieve active web server instance if running."""
    return GLOBAL_WEB_SERVER
