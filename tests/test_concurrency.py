"""Two writers at once: real processes against one library wait their turn and lose nothing."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time

from mima import db


def start(brain, *args: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "mima", "--json", *args], env=brain.subprocess_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_a_writer_waits_for_another_writer_to_finish(brain):
    brain.ask(None, "Create the library first?")
    holder = sqlite3.connect(brain.db)
    holder.execute("BEGIN IMMEDIATE")  # another writer is in the middle of a transaction
    proc = start(brain, "ask", "Do I wait my turn?", "--scope", "general")
    time.sleep(1.0)
    assert proc.poll() is None  # still waiting, not failed
    holder.commit()
    holder.close()
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, out + err


def test_many_writers_at_once_lose_nothing(brain):
    brain.ask(None, "Create the library first?")
    procs = [start(brain, "ask", f"Question {i}?", "--scope", "general") for i in range(8)]
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, out + err
    conn = sqlite3.connect(brain.db)
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 9
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def test_a_writer_held_up_too_long_fails_clearly(brain, monkeypatch):
    brain.ask(None, "Create the library first?")
    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 200)
    holder = sqlite3.connect(brain.db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        r = brain.run("--json", "ask", "Am I told why?", "--scope", "general")
    finally:
        holder.rollback()
        holder.close()
    assert r.exit_code == 1
    err = r.json["error"]
    assert err["code"] == "library_busy" and "run the command again" in err["message"]
    conn = sqlite3.connect(brain.db)
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 1  # nothing was changed
    conn.close()
