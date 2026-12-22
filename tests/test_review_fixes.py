"""Fixes from the December 2026 code review: each test fails on the code before the fix."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import pytest

from mima import db, index, markers


def _decide(brain, choice: str, *, supersedes=None) -> str:
    data = {"choice": choice, "rationale": "test"}
    if supersedes is not None:
        data["supersedes"] = supersedes
    return brain.ok("decision", "add", "--project", "fx", "--input", "-", "--actor", "claude",
                    input=json.dumps(data))["decision_id"]


def test_next_skips_implementations_of_superseded_decisions(brain):
    old = _decide(brain, "Retinex strength: .4 in both profiles")
    brain.ok("decision", "implement", "--decision", old, "--repo", "fx", "--ref", "abc123", "--actor", "claude")
    new = _decide(brain, "Retinex strength: 0 in GZW", supersedes=old)
    nxt = brain.ok("next", "--project", "fx")
    assert nxt["counts"]["unverified_implementations"] == 0
    assert nxt["next"]["action"] == "implement_decision" and nxt["next"]["id"] == new


def test_read_of_a_waiting_request_shows_the_prompt_with_its_markers(brain):
    req = brain.ask(None, "Is SQLite WAL safe on NFS?")["request_id"]
    rec = brain.ok("read", req)
    assert f"Mima-Request-Start: {req}" in rec["paste_ready_prompt"]
    assert f"Mima-Request-End: {req}" in rec["paste_ready_prompt"]
    text = brain.run("read", req).stdout
    assert f"Mima-Request-Start: {req}" in text and "copy from here" in text

    brain.import_file("a.md", brain.report_text(f"Mima-Request: {req}", "## Findings\n\nNo, not safely.\n"))
    assert "paste_ready_prompt" not in brain.ok("read", req)


def test_failed_upgrade_runs_again_next_time(brain, monkeypatch):
    _decide(brain, "Tonemap curve: fitted ACES")
    raw = sqlite3.connect(brain.db)
    raw.execute("PRAGMA user_version = 2")
    raw.close()

    def broken(conn, dec_id):
        raise RuntimeError("disk trouble")

    monkeypatch.setattr(index, "index_decision", broken)
    with pytest.raises(RuntimeError):
        db.connect(brain.db)
    raw = sqlite3.connect(brain.db)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 2  # not marked as done
    raw.close()

    monkeypatch.undo()
    conn = db.connect(brain.db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn.close()


def test_write_tx_keeps_the_original_error_when_sqlite_already_rolled_back(tmp_path):
    conn = db.connect(tmp_path / "brain.db")
    with pytest.raises(ValueError, match="the real error"):
        with db.write_tx(conn):
            conn.execute("ROLLBACK")  # as SQLite does by itself after disk full or an I/O error
            raise ValueError("the real error")
    conn.close()


def test_read_only_open_sees_writes_not_yet_checkpointed(tmp_path):
    path = tmp_path / "brain.db"
    writer = db.connect(path)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE probe (x)")  # stays in the WAL while the writer is open
    reader = db._open_read_only(path)
    try:
        names = {r[0] for r in reader.execute("SELECT name FROM sqlite_master")}
        assert "probe" in names
    finally:
        reader.close()
        writer.close()


def test_restore_stops_the_answer_listener_first(brain, tmp_path):
    brain.ask(None, "Will restore keep listener imports?")
    backup = tmp_path / "backup.db"
    brain.ok("library", "backup", str(backup))
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time; from pathlib import Path; from mima import listener\n"
         "held = listener.acquire(Path(sys.argv[1])); assert held is not None\n"
         "print('held', flush=True)\nwhile not listener.stop_requested(held): time.sleep(0.02)",
         str(brain.db)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        restored = brain.ok("library", "restore", str(backup), "--yes")
        assert restored["integrity"] == "ok"
        assert holder.wait(timeout=5) == 0  # stopped by the restore
    finally:
        if holder.poll() is None:
            holder.kill()
        holder.wait()


def test_a_short_answer_that_reuses_the_question_is_not_a_copy():
    prompt = "Is SQLite WAL safe on NFS?"
    assert not markers.is_prompt_echo("No, SQLite WAL is not safe on NFS.", prompt, "")
    assert markers.is_prompt_echo(prompt, prompt, "")


def test_a_second_answer_is_kept_and_reported(brain):
    req = brain.ask(None, "Which queue library?")["request_id"]
    first = brain.import_file("a.md", brain.report_text(f"Mima-Request: {req}", "## Findings\n\nUse RQ.\n"))
    assert "earlier_reports" not in first
    second = brain.import_file("b.md", brain.report_text(f"Mima-Request: {req}", "## Findings\n\nUse Celery.\n"))
    assert second["earlier_reports"] == [first["report_id"]]
    r = brain.run("import", str(brain.answers / "b.md"), "--yes")  # same file again: a duplicate, no note
    assert "already had an answer" not in r.stderr
