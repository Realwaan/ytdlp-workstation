"""
Shared pytest configuration.

Redirects every persistent file the workstation writes (config.json, history.json,
archive.txt, workstation.db, downloads/) into a throwaway temp folder BEFORE the
package is imported. Without this, tests calling ``AppState().set_config(...)``
silently overwrote the user's real ``data/config.json`` (e.g. pointing
``rank_download_dir`` at a pytest temp directory).
"""

import os
import shutil
import tempfile
from pathlib import Path
import subprocess

import pytest

_TEST_ROOT = tempfile.mkdtemp(prefix="ytdlp_ws_tests_")
os.environ["YTDLP_WS_DATA_DIR"] = os.path.join(_TEST_ROOT, "data")
os.environ["YTDLP_WS_DOWNLOAD_DIR"] = os.path.join(_TEST_ROOT, "downloads")

for _var in ("NO_PROXY", "no_proxy"):
    _parts = [p.strip() for p in os.environ.get(_var, "").split(",") if p.strip()]
    for _host in ("127.0.0.1", "localhost", "::1"):
        if _host not in _parts:
            _parts.append(_host)
    os.environ[_var] = ",".join(_parts)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)

@pytest.fixture
def fake_remux(monkeypatch):
    """Simulate a successful FFmpeg stream copy for synthetic fragment fixtures."""
    def run(args, **kwargs):
        source = Path(args[args.index("-i") + 1])
        Path(args[-1]).write_bytes(source.read_bytes())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr("ytdlp_workstation.engine.media_output.subprocess.run", run)
