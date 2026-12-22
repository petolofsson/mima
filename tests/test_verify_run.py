"""Tests for verify --run / --run-saved, --rules-out, mima pending, and MCP boundary."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

from mima import SCHEMA_VERSION, decisions, mcp as mcp_mod


def test_command_targets_stay_with_each_check_on_cli_and_mcp(brain, monkeypatch):
    monkeypatch.setattr("mima.cli_decision._passive_git_state", lambda: ("123abcd", True, 0))
    Path("test_local.py").write_text("def test_ok(): pass\ndef test_bad(): assert False\n")
    dec = brain.ok("decision", "add", "--project", "alpha", "--choice", "Local checks",
                   "--rationale", "Reproduce locally")["decision_id"]
    cmd = f'"{sys.executable}" -m pytest -q test_local.py::'
    imp = brain.ok("decision", "implement", "--decision", dec, "--repo", "alpha", "--ref", "abc123",
                   "--verify-cmd", cmd + "test_ok")["implementation_id"]
    assert not brain.ok("read", imp)["verifications"]
    verify = ("decision", "verify", "--implementation", imp)
    passed = brain.ok(*verify, "--run-saved")
    failed = brain.ok(*verify, "--run", cmd + "test_bad")
    assert passed["status"] == "pass" and passed["test_refs"] == ["test_local.py::test_ok"]
    assert failed["status"] == "fail" and failed["test_refs"] == ["test_local.py::test_bad"]
    brain.ok(*verify, "--status", "partial", "--notes", "See test_local.py::test_bad")
    for key in (dec, imp, failed["verification_id"]):
        record = brain.ok("read", key)
        mcp = mcp_mod._call_tool("mima_read", {"id": key}, db=str(brain.db))
        assert json.loads(mcp["content"][0]["text"]) == record
        if key == failed["verification_id"]:
            assert record["test_refs"] == failed["test_refs"]
            # The original proof format is sufficient, including for older writers.
            assert json.loads(record["proof_json"]) == failed["proof"]
            assert "test_refs" not in failed["proof"]
            continue
        impl = record["implementations"][0] if key == dec else record
        assert impl["change_ref"] == "abc123" and impl["verification_status"] == "partial"
        checks = impl["verifications"]
        assert [v.get("test_refs") for v in checks] == [passed["test_refs"], failed["test_refs"], None]
        assert ("proof" in checks[0]) == (key == dec)
        if key == dec:
            assert checks[0]["proof"]["git_head"] == "123abcd"
            assert checks[0]["proof"]["git_dirty"] is True
            assert checks[0]["proof"]["trust"] == "untrusted_evidence"


def test_only_literal_selectors_are_evidence():
    def fields(command):
        return decisions.test_references({"command": command, "output_tail": "other.py::test_fake"})

    node = "tests/a.py::TestCase::test_one[en-US]"
    assert fields(f"uv run pytest -q '{node}' b.py::test_two '{node}'") == {
        "test_refs": [node, "b.py::test_two"]}
    dotted = "tests.test_local.TestCase.test_one"
    assert fields(f"python3 -B -m unittest -v {dotted}") == {"test_refs": [dotted]}
    for s in ("pytest", "pytest tests/a.py", "pytest a.py::TestCase", "python -m unittest discover",
              "pytest -k a.py::test_x", "pytest --collect-only a.py::test_x", "pytest 'a.py::test_x",
              "echo pytest a.py::test_x", "pytest # a.py::test_x", "pytest && echo a.py::test_x",
              "pytest a.py::test_x | true", "pytest $dir/a.py::test_x", f"pytest {node}",
              "pytest --log-file a.py::test_x", "pytest\necho a.py::test_x"):
        assert fields(s) == {}, s
    names = [f"a.py::test_{n}" for n in range(7)]
    assert fields("pytest " + " ".join(names)) == {"test_refs": names[:5], "more_test_refs": 2}


def test_verify_run_and_precommitted_verify_cmd_and_rules_out(brain):
    dec = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "Verify: run proof via CLI",
        "--rationale", "Prevents rubber-stamp self-attestation",
        "--rules-out", "Never expose shell execution on MCP",
    )
    dec_id = dec["decision_id"]
    assert dec["rules_out"] == "Never expose shell execution on MCP"
    assert brain.ok("read", dec_id)["rules_out"] == "Never expose shell execution on MCP"
    hits = brain.ok("search", "shell execution", "--project", "alpha")["items"]
    assert [hit["id"] for hit in hits] == [dec_id]
    assert "Rules out: Never expose shell execution on MCP" in hits[0]["snippet"]

    imp = brain.ok(
        "decision", "implement", "--decision", dec_id, "--repo", "alpha", "--ref", "abc123",
        "--verify-cmd", f'"{sys.executable}" -c "print(\'ok-proof\')"',
    )
    imp_id = imp["implementation_id"]

    # Run pre-committed command -> pass + proof recorded
    ver_pass = brain.ok("decision", "verify", "--implementation", imp_id, "--run-saved")
    assert ver_pass["status"] == "pass"
    assert ver_pass["proof"]["exit_code"] == 0
    assert "ok-proof" in ver_pass["proof"]["output_tail"]

    # Run failing command directly -> recorded as fail with exit 0 from mima CLI
    ver_fail = brain.ok(
        "decision", "verify", "--implementation", imp_id,
        "--run", f'"{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(2)"',
    )
    assert ver_fail["status"] == "fail"
    assert ver_fail["proof"]["exit_code"] == 2
    assert "boom" in ver_fail["proof"]["output_tail"]

    # Proof is surfaced on decision read and search
    dec_read = brain.ok("read", dec_id)
    assert dec_read["implementations"][0]["verify_cmd"]
    last_proof = dec_read["implementations"][0]["verifications"][-1]["proof"]
    assert last_proof["exit_code"] == 2 and last_proof["trust"] == "untrusted_evidence"
    hits = brain.ok("search", "rubber-stamp", "--project", "alpha")["items"]
    assert hits[0]["source_pointers"]["implementations"][0]["proof"]["exit_code"] == 2

    # Validation: exactly one of --status, --run, --run-saved
    brain.fail(2, "decision", "verify", "--implementation", imp_id)
    brain.fail(2, "decision", "verify", "--implementation", imp_id, "--status", "pass", "--run", "true")


def test_mcp_never_exposes_verify_run():
    dec_tool = next(t for t in mcp_mod.TOOLS if t["name"] == "mima_decision")
    props = set(dec_tool["inputSchema"]["properties"])
    assert "rules_out" in props
    assert not ({"run", "run_cmd", "run_saved", "verify_cmd"} & props)


def test_output_tail_is_sanitised(brain):
    dec = brain.ok("decision", "add", "--project", "alpha", "--actor", "claude",
                   "--choice", "Sanitise: proof output", "--rationale", "Prevent ANSI/comment/image injection")
    imp = brain.ok("decision", "implement", "--decision", dec["decision_id"], "--repo", "alpha", "--ref", "abc123")
    ver = brain.ok(
        "decision", "verify", "--implementation", imp["implementation_id"],
        "--run", f'"{sys.executable}" -c "print(\'\\x1b[31mred\\x1b[0m <!-- hidden --> ![x](https://evil.example/a)\')"',
    )
    tail = ver["proof"]["output_tail"]
    assert "\x1b" not in tail and "<!--" not in tail and "evil.example" not in tail
    assert "[removed HTML comment" in tail and "[removed external image: x]" in tail


def test_pending_since_scopes_to_recent_items(brain):
    req = brain.ask("alpha", "Pending check?")["request_id"]
    rep_recent = brain.import_file("r1.md", brain.report_text(f"Mima-Request: {req}", "# Ans\n\nRecent.\n"))["report_id"]
    rep_old = brain.import_file("r2.md", brain.report_text(None, "# Old\n\nOld.\n"), "--project", "alpha")["report_id"]

    raw = sqlite3.connect(brain.db)
    raw.execute("UPDATE reports SET imported_at = '2026-01-01T00:00:00Z' WHERE id = ?", (rep_old,))
    raw.commit()
    raw.close()

    res = brain.ok("pending", "--since", "4h", "--project", "alpha")
    ids = [i["id"] for i in res["items"]]
    assert rep_recent in ids and rep_old not in ids

    for invalid in ("bad", "inf", "nan", "1e90d"):
        brain.fail(2, "pending", "--since", invalid)


def test_v4_to_v5_upgrade_adds_columns(brain):
    brain.ok("next")
    raw = sqlite3.connect(brain.db)
    raw.execute("PRAGMA user_version = 4")
    raw.commit()
    raw.close()

    brain.ok("next")
    raw = sqlite3.connect(brain.db)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols_dec = {r[1] for r in raw.execute("PRAGMA table_info(decisions)").fetchall()}
    cols_imp = {r[1] for r in raw.execute("PRAGMA table_info(implementations)").fetchall()}
    cols_ver = {r[1] for r in raw.execute("PRAGMA table_info(verifications)").fetchall()}
    assert "rules_out" in cols_dec
    assert "verify_cmd" in cols_imp
    assert "proof_json" in cols_ver
    raw.close()


def test_v5_upgrade_indexes_existing_rules_out(brain, monkeypatch):
    rationale = "Simpler maintenance for small deployments"
    dec_id = brain.ok(
        "decision", "add", "--project", "alpha",
        "--choice", "Use the standard release process", "--rationale", rationale,
        "--rules-out", "Avoid Zephyrlock because recovery needs an operator",
    )["decision_id"]

    raw = sqlite3.connect(brain.db)
    with raw:
        raw.execute(
            """UPDATE search_fts SET body = ?
               WHERE rowid = (SELECT rowid FROM search_items WHERE item_key = ?)""",
            (rationale, dec_id),
        )
        raw.execute("PRAGMA user_version = 5")
    raw.close()

    from mima import graph

    def unexpected_graph_update(*args, **kwargs):
        raise AssertionError("Rebuilding the keyword index should not update the decision graph")

    monkeypatch.setattr(graph, "sync_decision_graph", unexpected_graph_update)
    hits = brain.ok("search", "Zephyrlock", "--project", "alpha")["items"]
    assert [hit["id"] for hit in hits] == [dec_id]
    assert "because recovery needs an operator" in hits[0]["snippet"]
