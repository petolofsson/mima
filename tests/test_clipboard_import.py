"""Clipboard tools (with fake programs on PATH) and `mima import` routing without a question."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import mima.cli_capture as cli_mod
from mima import clipboard

BODY = "## Findings\n\nShort ids are fine.\n"


def fake_tool(bin_dir: Path, name: str, script: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)


@pytest.fixture
def bin_dir(tmp_path, monkeypatch) -> Path:
    """An empty PATH except for the fake tools a test puts there (and /bin for `cat`)."""
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}/usr/bin{os.pathsep}/bin")
    for name, _, _ in clipboard.COPY_TOOLS + clipboard.PASTE_TOOLS:
        if any((Path(p) / name).exists() for p in ("/usr/bin", "/bin")):
            fake_tool(d, name, "exit 127")  # hide a real tool installed on this machine
    return d


def test_copy_uses_the_first_tool_that_works(bin_dir, tmp_path):
    out = tmp_path / "copied"
    fake_tool(bin_dir, "wl-copy", "exit 1")  # installed but no Wayland session
    fake_tool(bin_dir, "xclip", f'[ "$1 $2" = "-selection clipboard" ] || exit 2; cat > "{out}"')
    assert clipboard.copy("héllo") == "xclip"
    assert out.read_text(encoding="utf-8") == "héllo"


def test_copy_and_paste_without_any_tool(bin_dir):
    assert clipboard.copy("x") is None
    assert clipboard.paste() == (None, None)


def test_paste_falls_back_to_the_next_tool(bin_dir):
    fake_tool(bin_dir, "xclip", "exit 1")
    fake_tool(bin_dir, "pbpaste", "printf 'mac'")
    assert clipboard.paste() == ("pbpaste", b"mac")
    fake_tool(bin_dir, "xsel", "printf 'x11'")
    assert clipboard.paste() == ("xsel", b"x11")


def test_paste_skips_a_tool_that_returns_nothing(bin_dir):
    fake_tool(bin_dir, "wl-paste", "exit 0")  # a Wayland clipboard that is empty
    fake_tool(bin_dir, "xclip", "printf 'x11'")  # the copy happened in an X11 app
    assert clipboard.paste() == ("xclip", b"x11")
    fake_tool(bin_dir, "xclip", "exit 0")
    assert clipboard.paste() == ("wl-paste", b"")  # all empty: the first empty tool


def clipboard_holds(monkeypatch, text: str | None) -> None:
    value = (None, None) if text is None else ("wl-paste", text.encode("utf-8"))
    monkeypatch.setattr(cli_mod, "_paste_from_clipboard", lambda: value)


def test_import_with_no_file_reads_the_clipboard_and_trusts_the_marker(brain, monkeypatch):
    req = brain.ask(None, "Are short ids enough?")["request_id"]
    clipboard_holds(monkeypatch, brain.report_text(f"Mima-Request: {req}", BODY))
    out = brain.ok("import")  # no --yes: the marker is the confirmation
    assert out["request_id"] == req and out["target"]["matched_by"] == "marker"
    assert out["target"]["file"] == "<clipboard>"


def test_import_with_empty_or_missing_clipboard(brain, monkeypatch):
    clipboard_holds(monkeypatch, "  \n")
    assert "clipboard is empty" in brain.fail(1, "import")["error"]["message"]
    clipboard_holds(monkeypatch, None)
    assert "no clipboard tool" in brain.fail(2, "import")["error"]["message"]


def test_only_waiting_request_is_proposed_but_still_confirmed(brain, monkeypatch):
    req = brain.ask(None, "Which clipboard tools exist?")["request_id"]
    clipboard_holds(monkeypatch, BODY)  # the marker was lost
    err = brain.fail(4, "import")["error"]
    assert err["details"]["target"]["request_id"] == req
    assert err["details"]["target"]["matched_by"] == "only_waiting_request"
    out = brain.ok("import", "--yes")
    assert out["request_id"] == req
    # Nothing waits any more, so the next unmarked answer is a standalone report.
    clipboard_holds(monkeypatch, "Another answer.\n")
    assert brain.ok("import", "--yes")["request_id"] is None


def test_two_waiting_requests_make_an_unmarked_answer_standalone(brain, monkeypatch):
    brain.ask(None, "First question?")
    brain.ask(None, "Second question?")
    clipboard_holds(monkeypatch, BODY)
    target = brain.fail(4, "import")["error"]["details"]["target"]
    assert target["request_id"] is None and target["matched_by"] == "option"


def test_text_import_shows_the_preview_without_asking(brain, monkeypatch):
    req = brain.ask(None, "Plain text output?")["request_id"]
    clipboard_holds(monkeypatch, brain.report_text(f"Mima-Request: {req}", BODY))
    r = brain.run("import")
    assert r.exit_code == 0, r.stdout + r.stderr
    assert "Marker: yes" in r.stdout and "Import into this target?" not in r.stdout


def test_without_a_clipboard_tool_the_answer_is_pasted_into_the_terminal(brain, monkeypatch):
    req = brain.ask(None, "Works with no tools installed?")["request_id"]
    clipboard_holds(monkeypatch, None)
    monkeypatch.setattr(cli_mod, "_stdin_is_terminal", lambda: True)
    r = brain.run("import", input=brain.report_text(f"Mima-Request: {req}", BODY))
    assert r.exit_code == 0, r.stdout + r.stderr
    assert "Paste the answer here" in r.stderr and "Marker: yes" in r.stdout
    assert brain.ok("read", req)["ingestion_state"] == "ingested"


def test_start_without_end_or_summary_warns_the_answer_may_be_cut_off(brain, monkeypatch):
    req = brain.ask(None, "Does a cut-off copy get noticed?")["request_id"]
    clipboard_holds(monkeypatch, f"Mima-Request-Start: {req}\n\n## Findings\n\nThe first half of")
    r = brain.run("import")
    assert r.exit_code == 0, r.stdout + r.stderr  # still imported: the person decides
    assert "may be cut off" in r.stderr
    assert brain.ok("read", req)["ingestion_state"] == "ingested"


@pytest.mark.parametrize("tail", [
    "Mima-Summary: Yes.\nMima-Tags: copy\nMima-Request-End: {req}\n",
    "Mima-Summary: Yes.\nMima-Tags: copy\n",  # only the last line was left behind: not cut off
])
def test_a_complete_answer_does_not_warn(brain, monkeypatch, tail):
    req = brain.ask(None, "Is a whole answer left alone?")["request_id"]
    text = f"Mima-Request-Start: {req}\n\n{BODY}\n" + tail.format(req=req)
    monkeypatch.setattr(cli_mod, "_paste_from_clipboard", lambda: ("wl-paste", text.encode()))
    out = brain.ok("import")
    assert out["target"]["looks_cut_off"] is False


def test_old_single_marker_answers_still_route_without_a_warning(brain, monkeypatch):
    req = brain.ask(None, "Do old answers still work?")["request_id"]
    clipboard_holds(monkeypatch, brain.report_text(f"Mima-Request: {req}", BODY))
    out = brain.ok("import")
    assert out["request_id"] == req and out["target"]["looks_cut_off"] is False
