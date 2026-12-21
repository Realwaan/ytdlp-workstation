"""Windows Terminal sends a paste as keystrokes even when a picker is open."""

import io
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ytdlp_workstation.cli import clipboard, input_reader
from ytdlp_workstation.cli.console import Console, visible_len
from ytdlp_workstation.core.state import AppState, DownloadJob


URL = "https://media.example.invalid/vdb/" + "aB3" * 45 + "/index-s1080p-v1-a1.m3u8?s=sample.4.A_b-9"


def keyboard(monkeypatch, keys):
    stream = iter(keys)
    fake = SimpleNamespace(kbhit=lambda: True, getwch=lambda: next(stream))
    monkeypatch.setattr(input_reader, "msvcrt", fake, raising=False)
    monkeypatch.setattr(input_reader, "is_interactive", lambda: True)


@pytest.mark.parametrize("paste", [URL + "\r\n", URL.upper() + "\r", "\x16"])
def test_clipboard_picker_ignores_repeated_paste(monkeypatch, capsys, paste):
    keyboard(monkeypatch, paste + "3")
    queue = MagicMock()
    clipboard._prompt_and_enqueue(URL, None, queue, AppState())
    queue.enqueue.assert_called_once()
    job = queue.enqueue.call_args.args[0]
    assert job.url == URL and job.display_title is None
    assert job.preset_override == 3
    out = capsys.readouterr().out
    assert "Link ignored" in out and "Enter movie/video title" not in out


def test_paste_without_newline_does_not_pick_default(monkeypatch):
    keyboard(monkeypatch, URL + "4")
    hits = iter([True] * len(URL) + [False, True])
    monkeypatch.setattr(input_reader.msvcrt, "kbhit", lambda: next(hits))
    clock = [0.0]
    monkeypatch.setattr(input_reader, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + 0.2)
    ))
    assert input_reader.prompt_video_quality(URL, state=AppState()) == (4, None)


def test_manual_title_still_works_and_rejects_urls(monkeypatch):
    keyboard(monkeypatch, "t" + URL + "\rtMy Movie\r3")
    job = DownloadJob(URL)
    assert input_reader.prompt_video_quality(URL, state=AppState(), job=job) == (3, None)
    assert job.display_title == "My Movie"


def test_line_mode_does_not_convert_url_into_default_choice(monkeypatch):
    monkeypatch.setattr(input_reader, "is_interactive", lambda: False)
    lines = iter([URL, "1080p"])
    monkeypatch.setattr(input_reader, "read_line", lambda *args: next(lines))
    assert input_reader.prompt_video_quality(URL, state=AppState()) == (3, None)


@pytest.mark.parametrize("width", [20, 79, 122])
def test_live_editor_keeps_every_redraw_on_one_row(monkeypatch, width):
    output = io.StringIO()
    console = Console(output)
    console._live = True
    monkeypatch.setattr(console, "_row_width", lambda: width)
    console.begin_prompt("\x1b[36m🎬 Enter movie/video title: \x1b[0m")
    for end in range(1, len(URL) + 1):
        console.set_buffer(URL[:end])
    assert console._prompt_row().endswith(URL[-6:])
    console.set_buffer(URL, 8)
    assert "https://" in console._prompt_row()
    console.set_status("other", "下載 " * 90)
    console.write("Background update\n")
    console.clear_status("other")
    for row in output.getvalue().replace("\r", "\n").splitlines():
        assert visible_len(row) <= width, row
    console.end_prompt()
    assert output.getvalue().endswith(URL + "\n")


def test_normal_command_paste_preserves_the_signed_url(monkeypatch):
    keyboard(monkeypatch, URL + "\r")
    assert input_reader.read_line(">>> ", AppState()) == URL
