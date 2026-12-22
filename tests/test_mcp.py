"""Tests for the stdio MCP server (`mima mcp`)."""

from __future__ import annotations

import io
import json
import subprocess
import sys

from mima import mcp as mcp_mod


def _rpc_roundtrip(messages: list[dict], *, db: str, actor: str = "claude") -> list[dict]:
    stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    stdout = io.StringIO()
    mcp_mod.serve(stdin=stdin, stdout=stdout, db=db, actor=actor)
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


def test_mcp_handshake_and_tools_list(brain):
    resps = _rpc_roundtrip(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "unknown/method"},
        ],
        db=str(brain.db),
    )
    assert [r["id"] for r in resps] == [1, 2, 3, 4]
    assert resps[0]["result"]["protocolVersion"] == "2025-03-26"
    assert resps[0]["result"]["serverInfo"]["name"] == "mima"
    assert resps[1]["result"] == {}
    tool_names = [t["name"] for t in resps[2]["result"]["tools"]]
    assert tool_names == [
        "mima_next",
        "mima_search",
        "mima_read",
        "mima_ask",
        "mima_wait",
        "mima_import",
        "mima_decision",
    ]
    assert resps[3]["error"]["code"] == -32601


def test_mcp_and_cli_share_minified_json_and_preserve_evidence(brain):
    rationale = 'Keep  double spaces, "quotes", å and 日本語.\nDo not drop this exception.'
    decision = brain.ok("decision", "add", "--project", "demo", "--choice", "Exports: Local only",
                        "--rationale", rationale)["decision_id"]
    for name, args, argv in (
        ("next", {"project": "demo"}, ["next", "--project", "demo"]),
        ("search", {"query": "exports", "project": "demo"}, ["search", "exports", "--project", "demo"]),
        ("read", {"id": decision}, ["read", decision]),
    ):
        result = mcp_mod._call_tool("mima_" + name, args, db=str(brain.db))
        assert not result["isError"]
        cli = brain.run("--json", *argv)
        assert cli.exit_code == 0
        expected = json.dumps(cli.json, ensure_ascii=False, separators=(",", ":"))
        assert cli.stdout == expected + "\n"
        assert result["content"][0]["text"] == expected
        if name == "read":
            assert cli.json["rationale"] == rationale


def test_mcp_full_research_and_decision_loop(brain, monkeypatch):
    from mima import cli_capture as cli_mod

    monkeypatch.setattr(cli_mod, "_poll_clipboard", lambda: ("wl-paste", ""))
    # 1. Ask via MCP (copy=False so no clipboard tool is needed in headless tests)
    ask_resp = _rpc_roundtrip(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "mima_ask",
                    "arguments": {
                        "project": "alpha",
                        "prompt": "Which queue should we use?\n\nNeed retries with SQLite.",
                        "copy": False,
                    },
                },
            }
        ],
        db=str(brain.db),
    )[0]
    assert ask_resp["result"]["isError"] is False
    ask_data = json.loads(ask_resp["result"]["content"][0]["text"])
    req_id = ask_data["request_id"]
    assert ask_data["ok"] is True

    # 2. Import an answer via MCP mima_import with a courier draft digest, then read + wait + review + decide + implement + verify + search
    imp_ans = _rpc_roundtrip(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
          "params": {"name": "mima_import", "arguments": {
              "request_id": req_id,
              "provider": "gemini-web",
              "summary": "Huey handles SQLite retries.",
              "tags": ["queue", "sqlite"],
              "findings": ["Huey supports SQLite retries"],
              "content": f"Mima-Request: {req_id}\n\n# Huey\n\nHuey supports SQLite retries.\n",
          }}}],
        db=str(brain.db),
    )[0]
    assert imp_ans["result"]["isError"] is False, imp_ans
    imp_text = imp_ans["result"]["content"][0]["text"]
    imp_payload = json.loads(imp_text)
    assert imp_text == json.dumps(imp_payload, ensure_ascii=False, separators=(",", ":"))
    rep_id = imp_payload["report_id"]
    assert imp_payload["draft_digest"]["draft"] is True
    assert imp_payload["draft_digest"]["summary"] == "Huey handles SQLite retries."

    loop_resps = _rpc_roundtrip(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "mima_wait", "arguments": {"request_id": req_id}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "mima_read", "arguments": {"id": rep_id, "outline_only": True}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "mima_decision", "arguments": {
                 "action": "review", "report_id": rep_id,
                 "findings": ["Huey supports SQLite retries"], "uncertainties": [], "citations": [],
             }}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "mima_decision", "arguments": {
                 "action": "add", "project": "alpha",
                 "choice": "Queue: Huey", "rationale": "Works with SQLite", "reports": [rep_id],
             }}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "mima_search", "arguments": {"query": "Huey", "project": "alpha"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "mima_next", "arguments": {"project": "alpha"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "mima_read", "arguments": {"id": rep_id, "section": "Huey"}}},
        ],
        db=str(brain.db),
    )

    for r in loop_resps:
        assert r["result"]["isError"] is False, r

    wait_data = json.loads(loop_resps[0]["result"]["content"][0]["text"])
    assert wait_data["status"] == "already_imported" and wait_data["report_id"] == rep_id

    dec_data = json.loads(loop_resps[3]["result"]["content"][0]["text"])
    dec_id = dec_data["decision_id"]

    search_data = json.loads(loop_resps[4]["result"]["content"][0]["text"])
    assert search_data["items"][0]["id"] == dec_id

    next_data = json.loads(loop_resps[5]["result"]["content"][0]["text"])
    assert next_data["next"]["action"] == "implement_decision"
    assert next_data["decisions"][0]["rationale"] == "Works with SQLite"

    # 3. Implement + verify
    imp_resp = _rpc_roundtrip(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
          "params": {"name": "mima_decision", "arguments": {
              "action": "implement", "decision_id": dec_id, "repo": "alpha", "change_ref": "abc1234",
          }}}],
        db=str(brain.db),
    )[0]
    imp_id = json.loads(imp_resp["result"]["content"][0]["text"])["implementation_id"]

    ver_resp = _rpc_roundtrip(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
          "params": {"name": "mima_decision", "arguments": {
              "action": "verify", "implementation_id": imp_id, "status": "pass",
          }}}],
        db=str(brain.db),
    )[0]
    assert json.loads(ver_resp["result"]["content"][0]["text"])["status"] == "pass"


def test_mcp_errors_and_subprocess_cli(brain):
    err_resps = _rpc_roundtrip(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "mima_read", "arguments": {"id": "dec_missing"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "mima_no_such_tool", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "mima_next", "arguments": {"cwd": "/nonexistent/path/xyz"}}},
        ],
        db=str(brain.db),
    )
    assert all(r["result"]["isError"] is True for r in err_resps)

    proc = subprocess.run(
        [sys.executable, "-m", "mima", "mcp", "--db", str(brain.db)],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n",
        capture_output=True,
        text=True,
        env=brain.subprocess_env(),
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    assert out["id"] == 1 and out["result"]["serverInfo"]["name"] == "mima"


def test_mcp_internal_error_returns_jsonrpc_32603(brain, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_mod, "_call_tool", boom)
    resps = _rpc_roundtrip(
        [{"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "mima_next", "arguments": {}}}],
        db=str(brain.db),
    )
    assert resps[0]["error"]["code"] == -32603
    assert "boom" in resps[0]["error"]["message"]


def test_replayed_import_cannot_replace_review_with_draft(brain):
    args = {"project": "demo", "content": "# Notes\n\nOriginal text.\n", "summary": "First draft"}

    def send():
        result = mcp_mod._call_tool("mima_import", args, db=str(brain.db))
        assert not result["isError"]
        return json.loads(result["content"][0]["text"])

    first = send()
    rep = first["report_id"]
    assert first["draft_digest"]["draft"]
    brain.ok("decision", "review", rep, "--finding", "DistinctiveQuasar")
    before = brain.ok("read", rep)
    args["summary"] = "Incoming draft"
    repeated = send()
    assert repeated["report_id"] == rep
    assert brain.ok("read", rep) == before
    assert repeated["draft_skipped"] == "already_reviewed" and "draft_digest" not in repeated
    assert brain.ok("search", "DistinctiveQuasar", "--project", "demo")["items"][0]["id"] == rep
    brain.fail(4, "decision", "review", rep, "--draft", "--finding", "stale")
    assert brain.ok("read", rep) == before
    brain.ok("decision", "review", rep, "--finding", "Revised")
    assert brain.ok("read", rep)["digest"]["findings"] == ["Revised"]


def test_mcp_literal_search_options(brain):
    brain.ok("decision", "add", "--project", "demo", "--choice", "Flags: Keep --help and -v",
             "--rationale", "Support --dry-run during previews.")
    for query in ("--help", "-v", "--dry-run", "--", "--compact", "--limit", "regular query"):
        for view in (None, "choices", "compact"):
            args = dict(query=query, project="demo", types=["decision"], limit=1)
            flags = ["--project", "demo", "--type", "decision", "--limit", "1"]
            if view:
                args[view] = True
                flags.append("--" + view)
            expected = brain.ok("search", *flags, "--", query)
            assert expected["query"] == query and expected["trust"] == "untrusted_evidence"
            result = mcp_mod._call_tool("mima_search", args, db=str(brain.db))
            assert not result["isError"]
            assert json.loads(result["content"][0]["text"]) == expected
