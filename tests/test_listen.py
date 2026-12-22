"""The listener `mima ask` starts: imports copied answers for every project, then exits on its own."""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

import mima.cli_capture as cli_mod
from mima import listener

BODY = "## Findings\n\nKeep one SQLite file per machine.\n"


class Feed(list):
    polls = 0


@pytest.fixture
def clipboard_feed(monkeypatch):
    """The clipboard shows each item in turn (one per poll), then keeps the last one."""
    feed = Feed()

    def paste():
        feed.polls += 1
        text = feed.pop(0) if len(feed) > 1 else (feed[0] if feed else None)
        return ("xclip", None if text is None else text.encode("utf-8"))

    monkeypatch.setattr(cli_mod, "_poll_clipboard", paste)
    now = [0.0]
    monkeypatch.setattr(cli_mod, "_sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(cli_mod, "_clock", lambda: now[0])
    return feed


def test_listen_imports_answers_for_every_project_then_exits(brain, clipboard_feed):
    a = brain.ask("alpha", "Which queue should alpha use?")
    b = brain.ask("beta", "Which cache should beta use?")
    clipboard_feed.extend([
        a["paste_ready_prompt"],
        "unrelated text",
        brain.report_text(f"Mima-Request: {b['request_id']}", BODY),
        brain.report_text(f"Mima-Request: {a['request_id']}", BODY),
    ])
    out = brain.ok("listen")
    assert out["status"] == "idle" and len(out["imported"]) == 2
    imported = {brain.ok("read", rep)["request_id"] for rep in out["imported"]}
    assert imported == {a["request_id"], b["request_id"]}


def test_listen_exits_at_once_when_nothing_is_waiting(brain, clipboard_feed):
    out = brain.ok("listen")
    assert out["status"] == "idle" and out["imported"] == []
    assert clipboard_feed.polls == 0  # the clipboard was never read


def test_listen_ignores_requests_asked_long_ago(brain, clipboard_feed):
    old = brain.ask(None, "An old question nobody answered?")
    long_ago = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=listener.LISTEN_WINDOW_S + 60))
    with sqlite3.connect(brain.db) as conn:
        conn.execute("UPDATE requests SET created_at = ? WHERE id = ?",
                     (long_ago.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), old["request_id"]))
    assert brain.ok("listen")["imported"] == []
    assert clipboard_feed.polls == 0


def test_only_one_listener_runs_per_library(brain, clipboard_feed):
    brain.ask(None, "Is anyone listening?")
    held = listener.acquire(brain.db)
    try:
        assert listener.is_running(brain.db)
        assert brain.ok("listen")["status"] == "already_running"
    finally:
        held.close()
    assert not listener.is_running(brain.db)


def test_ask_says_whether_a_listener_is_running(brain, monkeypatch):
    started = []
    monkeypatch.setattr(cli_mod, "_start_listener", lambda ctx: started.append(1) or True)
    assert brain.ask(None, "Listening?")["listening"] is True
    assert started == [1]
    monkeypatch.setattr(cli_mod, "_start_listener", lambda ctx: False)
    assert brain.ask(None, "Not listening?")["listening"] is False


def test_start_does_nothing_when_listening_is_turned_off(brain, monkeypatch):
    monkeypatch.setenv(listener.DISABLE_ENV, "1")
    spawned = []
    monkeypatch.setattr(listener.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert listener.start(brain.db, "claude") is False
    assert spawned == []


def test_start_spawns_one_detached_listener(brain, monkeypatch):
    monkeypatch.delenv(listener.DISABLE_ENV, raising=False)
    monkeypatch.setattr(listener, "can_listen", lambda: True)
    spawned = []
    monkeypatch.setattr(listener.subprocess, "Popen", lambda args, **k: spawned.append((args, k)))
    assert listener.start(brain.db, "claude") is True
    args, kwargs = spawned[0]
    assert args[-3:] == ["--db", str(brain.db), "listen"] and kwargs["start_new_session"] is True
    assert kwargs["env"]["MIMA_ACTOR"] == "claude"
    held = listener.acquire(brain.db)  # a listener is running: no second one
    try:
        assert listener.start(brain.db, "claude") is True and len(spawned) == 1
    finally:
        held.close()


def test_wait_leaves_the_clipboard_to_a_running_listener(brain, clipboard_feed):
    q = brain.ask(None, "Who imports this?")
    clipboard_feed.append(brain.report_text(f"Mima-Request: {q['request_id']}", BODY))
    held = listener.acquire(brain.db)
    try:
        r = brain.run("--json", "wait", q["request_id"], "--timeout", "3")
    finally:
        held.close()
    assert r.exit_code == 3 and r.json["error"]["code"] == "timeout"
    assert clipboard_feed.polls == 0  # wait never read the clipboard itself
    assert brain.ok("next")["unreviewed"] == []


def test_start_says_no_for_a_read_only_library(brain, monkeypatch, tmp_path):
    monkeypatch.setattr(listener, "can_listen", lambda: True)
    monkeypatch.setattr(listener.os, "access", lambda path, mode: False)
    spawned = []
    monkeypatch.setattr(listener.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert listener.start(brain.db, "claude") is False and spawned == []


def test_listen_keeps_going_when_the_library_is_busy_for_a_moment(brain, clipboard_feed, monkeypatch):
    import sqlite3

    q = brain.ask(None, "Busy library?")
    clipboard_feed.append(brain.report_text(f"Mima-Request: {q['request_id']}", BODY))
    real = cli_mod._import_copied_answer
    calls = [0]

    def flaky(*args):
        calls[0] += 1
        if calls[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(cli_mod, "_import_copied_answer", flaky)
    out = brain.ok("listen")
    assert len(out["imported"]) == 1 and calls[0] == 2
