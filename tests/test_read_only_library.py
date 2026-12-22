"""A library whose folder may not be written (a sandboxed agent): reads work, writes fail clearly."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mima import db, mcp

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")


@pytest.fixture
def read_only(brain):
    req = brain.ask(None, "Can a sandboxed agent still read?")["request_id"]
    brain.import_file("answer.md", brain.report_text(f"Mima-Request: {req}", "## Findings\n\nYes.\n"))
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(f"{brain.db}{suffix}")  # closed cleanly, as after a normal run
    brain.data_dir.chmod(0o555)
    yield brain, req
    brain.data_dir.chmod(0o755)


def test_reads_work_in_a_read_only_folder(read_only):
    brain, req = read_only
    r = brain.run("next", "--json")
    assert r.exit_code == 0, r.stdout + r.stderr
    assert "read-only" in r.stderr
    assert "warnings" not in r.json
    assert brain.ok("read", req)["ingestion_state"] == "ingested"
    assert brain.ok("search", "sandboxed")["count"] >= 1
    assert sorted(os.listdir(brain.data_dir)) == ["brain.db"]  # nothing was written


def test_writes_fail_with_a_clear_error_and_change_nothing(read_only):
    brain, _ = read_only
    err = brain.fail(1, "ask", "Another question?")["error"]
    assert err["code"] == "library_read_only"
    assert "sandbox" in err["message"] and "MIMA_DB" in err["message"]
    assert "restore" not in err["message"]
    assert sorted(os.listdir(brain.data_dir)) == ["brain.db"]


def test_no_library_and_no_way_to_create_one(brain):
    brain.data_dir.mkdir(parents=True, exist_ok=True)
    brain.data_dir.chmod(0o555)
    try:
        err = brain.fail(1, "next")["error"]
    finally:
        brain.data_dir.chmod(0o755)
    assert err["code"] == "library_read_only" and "no library" in err["message"]


@pytest.fixture
def snapshot(brain, tmp_path):
    """Keep the replacement in the WAL of an isolated, quiescent library."""
    def save(choice, *args, project="fx"):
        return brain.ok("decision", "add", "--project", project, "--choice", choice,
                        "--rationale", "test", *args)["decision_id"]

    old = save("Cache: store on disk")
    keeper = db.connect(brain.db)
    try:
        assert keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        main = brain.db.read_bytes()
        save("Output: plain text", project="other")
        wal = Path(f"{brain.db}-wal")
        unrelated = wal.read_bytes()
        new = save("Cache: use RAM", "--supersedes", old)
        assert brain.ok("read", old)["superseded_by"] == new
        assert brain.db.read_bytes() == main
        replacement = wal.read_bytes()
        assert len(replacement) > len(unrelated) > 0
    finally:
        keeper.close()

    folder = tmp_path / "snapshot"
    folder.mkdir()
    brain.db = folder / "brain.db"
    brain.db.write_bytes(main)
    brain.db.chmod(0o444)
    log = folder / "brain.db-wal"

    def lock(contents):
        log.write_bytes(contents)
        log.chmod(0o444)
        folder.chmod(0o555)

    try:
        yield old, new, lock, unrelated, replacement
    finally:
        folder.chmod(0o755)


def test_hidden_replacement_warns_on_cli_and_mcp(brain, snapshot):
    old, new, lock, _, replacement = snapshot
    lock(replacement)
    text = brain.run("next", "--project", "fx")
    assert text.exit_code == 0 and "WAL" in text.stderr
    assert "mima decision implement" not in text.stdout
    for name, args, argv in (
        ("next", {"project": "fx"}, ["--project", "fx"]),
        ("next", {"project": "fx", "compact": True}, ["--project", "fx", "--compact"]),
        ("search", {"query": "Cache", "project": "fx", "choices": True},
         ["Cache", "--project", "fx", "--choices"]),
        ("search", {"query": "RAM", "limit": 30}, ["RAM", "--limit", "30"]),
        ("search", {"query": "--help", "project": "fx", "compact": True},
         ["--project", "fx", "--compact", "--", "--help"]),
        ("read", {"id": old}, [old]),
        ("read", {"id": new}, [new]),
    ):
        cli = brain.run("--json", name, *argv)
        assert cli.exit_code == (3 if argv == [new] else 0)
        result = mcp._call_tool("mima_" + name, args, db=str(brain.db))
        assert result["isError"] == bool(cli.exit_code)
        data = cli.json
        assert json.loads(result["content"][0]["text"]) == data
        assert "WAL" in data["warnings"]["freshness_unverified"]
        if name == "next":
            assert data["next"]["action"] == "check_freshness"
            assert data["next"]["id"] is None and not data["next"].get("commands")
            assert "lookup_hint" not in data
        elif name == "search":
            assert data["query"] == args["query"]
            assert data["trust"] == "untrusted_evidence"
            assert cli.stdout.index('"freshness_unverified"') < cli.stdout.index('"items"')
            assert [r["id"] for r in data["items"]] == ([old] if args.get("choices") else [])
        elif argv == [old]:
            assert data["status"] == "active"
        else:
            assert data["error"]["code"] == "not_found"
    assert not Path(f"{brain.db}-shm").exists()
    assert Path(f"{brain.db}-wal").read_bytes() == replacement


def test_unrelated_wal_warns_without_claiming_replacement(brain, snapshot):
    old, _, lock, unrelated, _ = snapshot
    lock(unrelated)
    record = brain.ok("read", old)
    assert record["status"] == "active" and not record["superseded_by"]
    assert "freshness_unverified" in record["warnings"]


def test_accessible_wal_needs_no_warning(brain, snapshot):
    old, new, lock, _, replacement = snapshot
    lock(replacement)
    # Allow SQLite to build shared memory, then read the same files read-only.
    brain.db.parent.chmod(0o755)
    assert brain.ok("read", old)["superseded_by"] == new
    Path(f"{brain.db}-shm").chmod(0o444)
    brain.db.parent.chmod(0o555)
    record = brain.ok("read", old)
    assert record["superseded_by"] == new and "warnings" not in record
    action = brain.ok("next", "--compact", "--project", "fx")["next"]
    assert action["action"] == "implement_decision" and action["id"] == new
    assert Path(f"{brain.db}-wal").read_bytes() == replacement


def test_empty_wal_needs_no_warning(brain, snapshot):
    old, _, lock, _, _ = snapshot
    lock(b"")
    assert "warnings" not in brain.ok("read", old)
    assert brain.ok("next", "--project", "fx")["next"]["id"] == old


def test_inaccessible_wal_metadata_is_uncertain(brain, snapshot, monkeypatch):
    old, _, lock, _, replacement = snapshot
    lock(replacement)
    stat = Path.stat

    def restricted_stat(path, *args, **kwargs):
        if path == Path(f"{brain.db}-wal"):
            raise PermissionError
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", restricted_stat)
    assert "freshness_unverified" in brain.ok("read", old)["warnings"]
