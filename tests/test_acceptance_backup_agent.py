"""Acceptance 5: backup/restore fidelity and safe agent setup."""

from __future__ import annotations

import base64
import os

from conftest import FIXTURES

from mima.agent import END_MARKER, START_MARKER, render_routine


def fixture(name: str, **ids: str) -> bytes:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    for key, value in ids.items():
        text = text.replace("{{" + key + "}}", value)
    return text.encode("utf-8")


def build_library(brain, tmp_path) -> dict:
    q = brain.ask("alpha", "Which background job queue should project alpha use?")
    raw_a = fixture("provider-a-report.md", REQUEST_ID=q["request_id"])
    raw_b = fixture("provider-b-report.md", REQUEST_ID=q["request_id"])
    reports = {name: brain.import_file(name, raw)["report_id"] for name, raw in (("a.md", raw_a), ("b.md", raw_b))}
    brain.ok("decision", "review", reports["a.md"], "--input", str(FIXTURES / "review-digest.json"), "--provider", "Provider A")
    dec = brain.ok("decision", "add", "--project", "alpha", "--choice", "Use Huey with SQLite storage",
                   "--rationale", "No broker to operate.", "--report", reports["a.md"])["decision_id"]
    imp = brain.ok("decision", "implement", "--decision", dec, "--repo", "alpha-api", "--ref", "abc1234")["implementation_id"]
    brain.ok("decision", "verify", "--implementation", imp, "--status", "pass", "--notes", "staging ok")
    return {"request": q["request_id"], "reports": reports, "raw": {"a.md": raw_a, "b.md": raw_b},
            "decision": dec, "implementation": imp}


def snapshot(brain, lib) -> dict:
    snap = {}
    for name, rep in lib["reports"].items():
        rec = brain.ok("read", rep, "--raw")
        snap[rep] = rec
        assert base64.b64decode(rec["raw_base64"]) == lib["raw"][name]
    for ref in (lib["request"], lib["decision"], lib["implementation"]):
        snap[ref] = brain.ok("read", ref)
    snap["search"] = brain.ok("search", "background job queue", "--project", "alpha", "--limit", "50")["items"]
    snap["inbox"] = brain.ok("next", "--project", "alpha")["unreviewed"]
    return snap


def test_backup_corrupt_restore_full_fidelity(brain, tmp_path):
    lib = build_library(brain, tmp_path)
    before = snapshot(brain, lib)
    assert before["search"][0]["id"] == lib["decision"]
    assert {i["verification_status"] for i in before[lib["decision"]]["implementations"]} == {"pass"}

    dest = tmp_path / "backups" / "brain-backup.db"
    brain.fail(3, "library", "backup", str(dest))  # parent directory must exist
    dest.parent.mkdir()
    bk = brain.ok("library", "backup", str(dest))
    assert bk["integrity"] == "ok" and dest.is_file()
    counts = bk["counts"]
    assert counts["reports"] == 2 and counts["decisions"] == 1
    brain.fail(4, "library", "backup", str(dest))  # never overwrites an existing file

    # Corrupt the live database.
    for suffix in ("-wal", "-shm"):
        p = brain.db.with_name(brain.db.name + suffix)
        if p.exists():
            p.unlink()
    brain.db.write_bytes(b"this is not a sqlite database" * 100)
    broken = brain.run("--json", "search", "job queue")
    assert broken.exit_code != 0

    # --json without --yes refuses and changes nothing.
    brain.fail(4, "library", "restore", str(dest))
    assert brain.db.read_bytes().startswith(b"this is not")

    restored = brain.ok("library", "restore", str(dest), "--yes")
    assert restored["integrity"] == "ok" and restored["counts"] == counts
    assert restored["previous_db_saved_as"] and os.path.exists(restored["previous_db_saved_as"])

    after = snapshot(brain, lib)
    assert after == before

    # A non-library file is refused as a restore source.
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"garbage")
    brain.fail(1, "library", "restore", str(junk), "--yes")
    assert snapshot(brain, lib) == before


def test_setup_agent_twice_preserves_user_notes(brain, tmp_path):
    claude_md = tmp_path / "repo" / "CLAUDE.md"
    claude_md.parent.mkdir()
    head = "# My project\n\nUser notes: always run `make lint` before committing.\n"
    tail = "\n## More notes\n\n- Never touch prod.\n"
    claude_md.write_text(head + tail, encoding="utf-8")

    first = brain.ok("setup", "agent", "--file", str(claude_md))
    assert first["status"] == "updated"
    text1 = claude_md.read_text(encoding="utf-8")
    assert text1.startswith(head + tail)
    assert text1.count(START_MARKER) == 1 and text1.count(END_MARKER) == 1
    assert render_routine() in text1

    # User edits around the block, then setup runs again for another agent.
    text1 = text1 + "\nTrailing note added later.\n"
    claude_md.write_text(text1, encoding="utf-8")
    second = brain.ok("setup", "agent", "--file", str(claude_md), "--actor", "codex")
    assert second["status"] == "updated"
    text2 = claude_md.read_text(encoding="utf-8")
    assert text2.count(START_MARKER) == 1 and text2.count(END_MARKER) == 1
    assert render_routine("codex") in text2 and render_routine() not in text2
    start, end = text2.index(START_MARKER), text2.index(END_MARKER) + len(END_MARKER) + 1
    s1, e1 = text1.index(START_MARKER), text1.index(END_MARKER) + len(END_MARKER) + 1
    assert text2[:start] == text1[:s1] == head + tail + "\n"
    assert text2[end:] == text1[e1:] == "\nTrailing note added later.\n"

    third = brain.ok("setup", "agent", "--file", str(claude_md), "--actor", "codex")
    assert third["status"] == "unchanged"
    assert claude_md.read_text(encoding="utf-8") == text2

    # Broken markers: refuse, file untouched.
    bad = text2 + START_MARKER + "\n"
    claude_md.write_text(bad, encoding="utf-8")
    brain.fail(4, "setup", "agent", "--file", str(claude_md), "--actor", "codex")
    assert claude_md.read_text(encoding="utf-8") == bad

    # New file, and --print writes nothing.
    fresh = tmp_path / "other" / "AGENTS.md"
    assert brain.ok("setup", "agent", "--file", str(fresh))["status"] == "created"
    printed = brain.ok("setup", "agent", "--file", str(tmp_path / "none.md"), "--print")
    assert printed["status"] == "printed" and printed["warnings"] == []
    assert not (tmp_path / "none.md").exists()


def test_setup_agent_hints_when_claude_md_does_not_read_agents_md(brain, tmp_path):
    repo = tmp_path / "hintrepo"
    repo.mkdir()
    agents = repo / "AGENTS.md"

    no_claude = brain.ok("setup", "agent", "--file", str(agents))
    assert "create CLAUDE.md" in no_claude["hint"]

    (repo / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")
    missing = brain.ok("setup", "agent", "--file", str(agents))
    assert "add the line @AGENTS.md" in missing["hint"]

    (repo / "CLAUDE.md").write_text("# Notes\n@AGENTS.md\n", encoding="utf-8")
    assert brain.ok("setup", "agent", "--file", str(agents))["hint"] is None

    assert brain.ok("setup", "agent", "--file", str(repo / "CLAUDE.md"))["hint"] is None
