"""`mima wait`: the agent waits in the background; the owner only copies the AI's reply."""

from __future__ import annotations

import pytest

import mima.cli_capture as cli_mod

BODY = "## Findings\n\nA SQLite-backed queue is enough until a second worker host is needed.\n"


@pytest.fixture
def clipboard_feed(monkeypatch):
    """The clipboard shows each item of a list in turn (one per poll), then keeps the last one.

    Time is fake: each poll's sleep moves the clock on one second.
    """
    feed: list[str | None] = []
    now = [0.0]

    def paste():
        text = feed.pop(0) if len(feed) > 1 else (feed[0] if feed else None)
        return ("wl-paste", None if text is None else text.encode("utf-8"))

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(cli_mod, "_poll_clipboard", paste)
    monkeypatch.setattr(cli_mod, "_sleep", sleep)
    monkeypatch.setattr(cli_mod, "_clock", lambda: now[0])
    return feed


def test_wait_skips_the_prompt_and_other_copies_then_imports_the_answer(brain, clipboard_feed):
    q = brain.ask(None, "Which background job queue should we use?")
    other = brain.ask(None, "How should the CLI be structured?")
    answer = brain.report_text(f"Mima-Request: {q['request_id']}", BODY)
    clipboard_feed.extend([
        q["paste_ready_prompt"],                                            # the prompt, just copied
        "some unrelated text the owner copied",
        brain.report_text(f"Mima-Request: {other['request_id']}", BODY),  # another request's answer
        answer,
    ])
    out = brain.ok("wait", q["request_id"])
    assert out["status"] == "imported" and out["request_id"] == q["request_id"]
    assert out["next_command"] == f"mima read {out['report_id']} --json"
    assert out["question"] == "Which background job queue should we use?"
    assert out["looks_cut_off"] is False
    assert brain.ok("read", out["report_id"])["content"] == answer
    assert brain.ok("next")["unreviewed"][0]["id"] == out["report_id"]
    # Nothing else that passed through the clipboard was stored.
    assert [r["id"] for r in brain.ok("next")["unreviewed"]] == [out["report_id"]]


def test_wait_with_no_request_watches_every_waiting_one(brain, clipboard_feed):
    brain.ask(None, "First question?")
    second = brain.ask(None, "Second question?")
    clipboard_feed.append(brain.report_text(f"Mima-Request: {second['request_id']}", BODY))
    assert brain.ok("wait")["request_id"] == second["request_id"]


def test_wait_gives_up_after_the_timeout_and_imports_nothing(brain, clipboard_feed):
    q = brain.ask(None, "Does anyone answer?")
    clipboard_feed.append(q["paste_ready_prompt"])
    r = brain.run("--json", "wait", q["request_id"], "--timeout", "5")
    assert r.exit_code == 3
    assert r.json["error"]["code"] == "timeout" and "mima import" in r.json["error"]["message"]
    assert brain.ok("next")["unreviewed"] == []


def test_wait_ends_when_the_answer_was_imported_by_hand(brain, clipboard_feed):
    q = brain.ask(None, "Imported by hand?")
    rep = brain.import_file("a.md", brain.report_text(f"Mima-Request: {q['request_id']}", BODY))["report_id"]
    clipboard_feed.append(None)
    out = brain.ok("wait", q["request_id"])
    assert out["status"] == "already_imported" and out["report_id"] == rep


def test_wait_refuses_when_there_is_nothing_to_wait_for(brain, clipboard_feed):
    brain.fail(3, "wait")
    brain.fail(3, "wait", "req_zzzzzzzz")


def test_wait_without_a_clipboard_tool_says_to_install_one(brain, monkeypatch):
    q = brain.ask(None, "No clipboard?")
    monkeypatch.setattr(cli_mod, "_poll_clipboard", lambda: (None, None))
    monkeypatch.setattr(cli_mod.clipboard, "installed_poll_tools", lambda env=None: [])
    monkeypatch.setattr(cli_mod.clipboard, "is_gnome_wayland", lambda env=None: False)
    r = brain.run("--json", "wait", q["request_id"])
    msg = r.json["error"]["message"]
    assert r.exit_code == 2 and "no clipboard tool is installed" in msg and "mima import" in msg

GNOME = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}


def test_wait_never_polls_wl_paste_on_gnome_wayland():
    from mima import clipboard

    names = lambda env: [name for name, _, _ in clipboard.poll_tools(env)]  # noqa: E731
    assert names(GNOME) == ["xclip", "xsel", "pbpaste"]
    assert names({**GNOME, "XDG_CURRENT_DESKTOP": "KDE"})[0] == "wl-paste"
    assert names({"XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "GNOME"})[0] == "wl-paste"  # X11: unused
    assert clipboard.PASTE_TOOLS[0][1][:2] == ["--type", "text"]  # an image on the clipboard is not read


def test_wait_on_gnome_without_xclip_says_to_import(brain, monkeypatch):
    q = brain.ask(None, "GNOME?")
    monkeypatch.setattr(cli_mod, "_poll_clipboard", lambda: (None, None))
    monkeypatch.setattr(cli_mod.clipboard, "installed_poll_tools", lambda env=None: [])
    monkeypatch.setattr(cli_mod.clipboard, "is_gnome_wayland", lambda env=None: True)
    r = brain.run("--json", "wait", q["request_id"])
    assert r.exit_code == 2
    assert "GNOME" in r.json["error"]["message"] and "mima import" in r.json["error"]["message"]


def test_wait_in_a_stale_session_says_the_desktop_is_out_of_reach(brain, monkeypatch):
    """tmux/herdr/SSH started outside this login: tools are installed but cannot reach the desktop."""
    q = brain.ask(None, "Stale tmux?")
    monkeypatch.setattr(cli_mod, "_poll_clipboard", lambda: (None, None))
    monkeypatch.setattr(cli_mod.clipboard, "installed_poll_tools", lambda env=None: ["wl-paste", "xclip"])
    monkeypatch.setattr(cli_mod.clipboard, "desktop_reachable", lambda env=None, platform=None: False)
    r = brain.run("--json", "wait", q["request_id"])
    msg = r.json["error"]["message"]
    assert r.exit_code == 2 and "wl-paste and xclip could not reach your desktop" in msg
    assert "tmux" in msg and "mima import" in msg and "no clipboard tool" not in msg


def test_wait_keeps_waiting_when_the_clipboard_is_just_empty(brain, clipboard_feed, monkeypatch):
    q = brain.ask(None, "Empty clipboard first?")
    clipboard_feed.extend([None, None, brain.report_text(f"Mima-Request: {q['request_id']}", BODY)])
    real = cli_mod._poll_clipboard
    monkeypatch.setattr(cli_mod, "_poll_clipboard", lambda: (None, None) if real()[1] is None else real())
    monkeypatch.setattr(cli_mod.clipboard, "installed_poll_tools", lambda env=None: ["wl-paste"])
    monkeypatch.setattr(cli_mod.clipboard, "desktop_reachable", lambda env=None, platform=None: True)
    assert brain.ok("wait", q["request_id"])["status"] == "imported"


def test_desktop_reachable_checks_the_session_sockets(tmp_path):
    from mima import clipboard

    (tmp_path / "wayland-1").touch()
    run = str(tmp_path)
    assert clipboard.desktop_reachable({"WAYLAND_DISPLAY": "wayland-1", "XDG_RUNTIME_DIR": run}, platform="linux")
    assert not clipboard.desktop_reachable({"WAYLAND_DISPLAY": "wayland-9", "XDG_RUNTIME_DIR": run},
                                           platform="linux")  # a session that is gone
    assert not clipboard.desktop_reachable({}, platform="linux")
    assert clipboard.desktop_reachable({"DISPLAY": "localhost:10.0"}, platform="linux")  # SSH -X: assumed
    assert not clipboard.desktop_reachable({"DISPLAY": ":987"}, platform="linux")
    assert clipboard.desktop_reachable({}, platform="darwin")
    # GNOME polls through XWayland only, so a live Wayland socket alone is not enough there.
    gnome = {**GNOME, "WAYLAND_DISPLAY": "wayland-1", "XDG_RUNTIME_DIR": run}
    assert not clipboard.desktop_reachable(gnome, platform="linux")

def test_wait_on_macos_explains_the_paste_permission(brain, clipboard_feed, monkeypatch):
    q = brain.ask(None, "macOS?")
    clipboard_feed.append(brain.report_text(f"Mima-Request: {q['request_id']}", BODY))
    monkeypatch.setattr(cli_mod.sys, "platform", "darwin")
    r = brain.run("wait", q["request_id"])
    assert r.exit_code == 0 and "Paste from Other Apps" in r.stderr
