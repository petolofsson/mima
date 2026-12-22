"""Reproductions from the independent review. All libraries and projects are temporary."""

import http.client
import io
import json
import sqlite3
from contextlib import closing

import pytest

from mima import cli_capture, cli_decision, db, graph, listener, maintenance, mcp, projects, providers


def test_restore_refuses_busy_library_and_preserves_last_good_copy(brain):
    brain.ask("app", "First question?")
    backup = brain.root / "backup"
    brain.ok("library", "backup", str(backup))
    brain.ask("app", "Second question?")
    with closing(sqlite3.connect(brain.db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        brain.fail(4, "library", "restore", str(backup), "--yes")
        assert writer.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2
    restored = brain.ok("library", "restore", str(backup), "--yes")
    for path, count in [(restored["previous_db_saved_as"], 2), (brain.db, 1)]:
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == count


@pytest.mark.parametrize("damage", ["checksum", "table"])
def test_restore_rejects_damaged_backup_before_touching_live_db(brain, damage):
    brain.import_file("doc.md", "# Retry\nKeep failures", "--project", "app")
    backup = brain.root / "backup"
    brain.ok("library", "backup", str(backup))
    with closing(sqlite3.connect(backup, isolation_level=None)) as conn:
        if damage == "checksum":
            conn.execute("DROP TRIGGER trg_reports_bytes_immutable")
            conn.execute("UPDATE reports SET raw_bytes=x'ff'")
        else:
            conn.execute("DROP TABLE graph_edges")
    brain.fail(1, "library", "restore", str(backup), "--yes")
    assert len(brain.ok("next", "--project", "app")["unreviewed"]) == 1


def test_backup_never_overwrites_a_concurrent_destination(brain, monkeypatch):
    brain.ok("next")
    assert brain.db.stat().st_mode & 0o077 == 0
    dest = brain.root / "backup"
    original = maintenance.validate_library

    def race(conn):
        dest.write_text("already published")
        return original(conn)

    monkeypatch.setattr(maintenance, "validate_library", race)
    brain.fail(4, "library", "backup", str(dest))
    assert dest.read_text() == "already published"


def test_listener_does_not_follow_symlink_or_treat_old_pid_as_command(brain):
    victim = brain.root / "unrelated"
    victim.write_text("1234")
    listener.lock_path(brain.db).symlink_to(victim)
    assert listener.acquire(brain.db) is None
    assert victim.read_text() == "1234"


def test_offline_review_invalidates_changed_inputs_only(brain, monkeypatch):
    monkeypatch.setattr(db, "_local_installed", lambda: True)
    vec = graph.pack_vec([1.0, 0.0])
    monkeypatch.setattr(providers, "_embed_local", lambda texts: ("model", [vec] * len(texts)))
    rid = brain.import_file("doc.md", "# Retry\nRetain failures", "--project", "app")["report_id"]
    did = brain.ok("decision", "add", "--project", "app", "--choice", "Retry: cap attempts",
                   "--rationale", "limit load", "--report", rid)["decision_id"]
    with closing(sqlite3.connect(brain.db)) as conn:
        def vectors():
            return dict(conn.execute("SELECT node_key, vec FROM graph_nodes"))
        before = vectors()
        assert len(before) >= 3 and all(before.values())
        monkeypatch.setenv("MIMA_NO_EMBED", "1")
        brain.ok("decision", "review", rid, "--input", "-", input=json.dumps({
            "findings": ["Never retry permanent errors"], "tags": ["permanent"]}))
        assert vectors() == {**before, rid: None, did: None}
        assert not conn.execute("SELECT 1 FROM graph_edges WHERE kind='similar_to'").fetchone()
        monkeypatch.delenv("MIMA_NO_EMBED")
        brain.ok("library", "reindex")
        assert vectors() == before


def test_full_reindex_builds_edges_from_final_vectors(brain, monkeypatch):
    monkeypatch.setattr(db, "_local_installed", lambda: True)
    x, y = graph.pack_vec([1.0, 0.0]), graph.pack_vec([0.0, 1.0])
    monkeypatch.setattr(providers, "_embed_local", lambda texts: ("model", [x] * len(texts)))
    for choice in ["Mango", "Pear", "Apple"]:
        brain.ok("decision", "add", "--project", "app", "--choice", choice, "--rationale", "Fruit",
                 "--supersedes", "none")
    monkeypatch.setattr(providers, "_embed_local", lambda texts: ("model", [y if "Pear" in t else x for t in texts]))
    assert brain.ok("library", "reindex", "--all")["similar_edges"] == 2


def test_search_holds_one_snapshot_during_replacement(brain, monkeypatch):
    old = brain.ok("decision", "add", "--project", "app", "--choice", "Queue: batch",
                   "--rationale", "Throughput")["decision_id"]
    new = []

    def replace(conn, *args, **kwargs):
        assert conn.in_transaction
        new.append(brain.ok("decision", "add", "--project", "app", "--choice", "Queue: stream",
                            "--rationale", "Latency", "--supersedes", old)["decision_id"])
        return {}

    with monkeypatch.context() as patch:
        patch.setattr(graph, "vector_scores", replace)
        result = brain.ok("search", "Queue", "--project", "app", "--choices")
        assert [x["id"] for x in result["items"]] == [old]
    result = brain.ok("search", "Queue", "--project", "app", "--choices")
    assert [x["id"] for x in result["items"]] == new


def test_interrupted_provider_falls_back(brain, monkeypatch):
    def interrupted(*args, **kwargs):
        raise http.client.IncompleteRead(b"partial")
    monkeypatch.setattr(providers.urllib.request, "urlopen", interrupted)
    assert providers._embed_gemini(["hello"], "fake") is None
    assert providers._embed_openai_compat(["hello"], "https://example.invalid", "fake") is None
    assert providers._embed_ollama(["hello"], "http://localhost") is None


def test_shared_remote_cannot_cross_projects_or_undo_unlink(brain):
    remote = "https://user:secret@example.com/org/app.git?token=hidden#branch"
    a, b, c = [projects.Repo(root, remote) for root in ("a", "b", "c")]
    with closing(db.connect(brain.db)) as conn:
        assert projects.link(conn, a, "one")["remote_url"] == "https://example.com/org/app"
        projects.link(conn, b, "two")
        assert projects.linked_project(conn, c) is None
        assert projects.unlink(conn, a) == 1
        assert projects.linked_project(conn, a) is None
        assert projects.linked_project(conn, b) == "two"
        conn.read_only = True
        assert projects.linked_project(conn, c) == "two"
        assert conn.execute("SELECT COUNT(*) FROM repo_links").fetchone()[0] == 1
    brain.fail(2, "search", "retry", "--project", "one", "--scope", "general")


@pytest.mark.parametrize("name,args", [
    ("mima_read", {"id": "--help"}), ("mima_wait", {"request_id": "--help"}),
    ("mima_decision", {"action": "review", "report_id": "--help", "findings": ["test"]}),
])
def test_mcp_ids_are_data(brain, name, args):
    reply = mcp._call_tool(name, args, db=str(brain.db))
    assert reply["isError"] and not json.loads(reply["content"][0]["text"])["ok"]


def test_mcp_resolves_relative_database_before_switching_repos(brain, monkeypatch):
    monkeypatch.chdir(brain.data_dir)
    brain.ask("app", "Question?")
    call = {"id": 1, "method": "tools/call", "params": {
        "name": "mima_next", "arguments": {"cwd": str(brain.root), "project": "app", "compact": True},
    }}
    out = io.StringIO()
    mcp.serve(io.StringIO(json.dumps(call)), out, db=brain.db.name)
    reply = json.loads(out.getvalue())["result"]
    assert json.loads(reply["content"][0]["text"])["counts"]["awaiting_requests"] == 1
    assert not (brain.root / brain.db.name).exists()


def test_mcp_rejects_invalid_params_and_reports_import_when_draft_fails(brain):
    for params in ([], {"arguments": []}):
        reply = mcp.handle_message({"id": 1, "method": "tools/call", "params": params})
        assert reply["error"]["code"] == -32602
    reply = mcp._call_tool("mima_import", {"project": "app", "content": "# Retry\nEvidence",
                                             "summary": "x" * 10000}, db=str(brain.db))
    failure = json.loads(reply["content"][0]["text"])
    assert reply["isError"] and failure["import_status"] == "imported"
    pending = brain.ok("pending", "--project", "app", "--since", "4h")
    assert pending["trust"] == "untrusted_evidence"
    assert pending["items"][0]["id"] == failure["report_id"]


def test_wait_uses_first_copy_and_remembers_truncation(brain, monkeypatch):
    req = brain.ask("app", "どのように保存しますか？")
    rid = req["request_id"]
    brain.fail(4, "import", "-", "--yes", input=req["paste_ready_prompt"])
    marker = f"Mima-Request-Start: {rid}\n"
    brain.fail(1, "import", "-", "--yes", input=marker)
    copies = iter([("test", (marker + "Use a local database.").encode())])
    monkeypatch.setattr(cli_capture, "_poll_clipboard", lambda: next(copies))
    first = brain.ok("wait", rid, "--timeout", "1")
    assert first["looks_cut_off"]
    cached = brain.ok("wait", rid)
    assert cached["looks_cut_off"] and cached["report_id"] == first["report_id"]


def test_verify_preflight_and_subprocess_failures(brain, monkeypatch):
    marker = brain.root / "unexpected"
    brain.fail(3, "decision", "verify", "--implementation", "imp_00000000-0000-4000-8000-000000000000",
               "--run", f"touch {marker}")
    assert not marker.exists()
    assert cli_decision._run_verification_cmd(r"printf '\377'")[1]["output_tail"] == "�"
    monkeypatch.setattr(cli_decision, "VERIFY_TIMEOUT_S", 0.05)
    assert cli_decision._run_verification_cmd("sleep 5 & wait")[1]["exit_code"] == 124
