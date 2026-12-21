"""Check the same fragment settings across all three download paths."""

from unittest.mock import patch

import pytest

from ytdlp_workstation.cli.command_dispatcher import handle_user_command
from ytdlp_workstation.core.config import ConfigManager, parallel_fragments
from ytdlp_workstation.core.state import AppState, DownloadJob
from ytdlp_workstation.engine import hls_turbo
from ytdlp_workstation.engine.format_builder import build_native_ytdlp_opts, build_subprocess_command


@pytest.mark.parametrize("workers, limit, override, expected", [
    (1, "none", "auto", 32),
    (1, "OFF", "auto", 32),
    (2, "none", "auto", 16),
    (1, "5M", "auto", 16),
    (1, "none", 8, 8),
    (1, "none", 999, 32),
])
def test_parallelism_and_rate_policy(tmp_path, workers, limit, override, expected):
    config = {"download_dir": str(tmp_path), "max_concurrent_downloads": workers,
              "speed_limit": limit, "parallel_fragments": override}
    job = DownloadJob("https://example.invalid/test.m3u8", display_title="Test")
    opts, _ = build_native_ytdlp_opts(job, config)
    cmd, _ = build_subprocess_command(job, config)
    assert opts["concurrent_fragment_downloads"] == expected
    assert cmd[cmd.index("-N") + 1] == str(expected)
    with patch.object(hls_turbo, "is_rust_enabled", return_value=True), \
         patch.object(hls_turbo, "rust_core") as rust:
        if limit == "5M":
            assert not hls_turbo.is_hls_turbo_candidate(job, config)
            assert opts["ratelimit"] == 5 * 1024**2
            assert cmd[cmd.index("--limit-rate") + 1] == limit
        else:
            assert "ratelimit" not in opts and "--limit-rate" not in cmd
            assert hls_turbo.is_hls_turbo_candidate(job, config)
            rust.download_hls_stream.return_value = ("cancelled", 0, 0, 1)
            hls_turbo.run_hls_turbo_download(job, config)
            assert rust.download_hls_stream.call_args.args[5] == expected


def test_fragment_command_persists_and_resets(tmp_path, capsys):
    path = tmp_path / "config.json"
    state = AppState(ConfigManager(path))
    state.set_config("max_concurrent_downloads", 1)
    for command in ("fragments 8", "fragments 0", "fragments 33", "fragments"):
        handle_user_command(command, None, state=state)
    assert ConfigManager(path).get("parallel_fragments") == 8
    assert "up to 8 fragments" in capsys.readouterr().out
    handle_user_command("fragments auto", None, state=state)
    handle_user_command("limit off", None, state=state)
    assert parallel_fragments(ConfigManager(path).data) == 32
