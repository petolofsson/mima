"""Exercise compact views through the MCP server with a disposable library."""

import json

from mima import mcp, research


def call(brain, tool, **args):
    result = mcp.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "mima_" + tool, "arguments": args}}, db=str(brain.db)
    )["result"]
    data = json.loads(result["content"][0]["text"])
    assert data["ok"] and not result["isError"]
    return data


def decide(brain, choice, project="demo", supersedes="none"):
    return brain.ok("decision", "add", "--project", project, "--choice", choice,
                    "--rationale", "A long explanation. " * 15, "--supersedes", supersedes)["decision_id"]


def test_overview_retains_latest_check_even_with_empty_queue(brain):
    dec = decide(brain, "Queue: SQLite")
    imp = brain.ok("decision", "implement", "--decision", dec, "--repo", "demo",
                   "--ref", "abc1234")["implementation_id"]
    for check in ("fail", "partial", "pass"):
        brain.ok("decision", "verify", "--implementation", imp, "--status", check, "--notes", "fixture")
        full = call(brain, "next", project="demo")
        assert full == call(brain, "next", project="demo", compact=False)
        brief = call(brain, "next", project="demo", compact=True)
        assert brief == brain.ok("next", "--project", "demo", "--compact")
        rendered = brain.run("next", "--project", "demo", "--compact")
        assert rendered.exit_code == 0 and "Active decisions: 1" in rendered.stdout
        for key in ("scope", "trust", "evidence_notice", "counts"):
            assert brief[key] == full[key]
        assert brief["active_decisions"] == 1 and "decisions" not in brief
        if check == "pass":
            assert brief["alerts"] == {} and brief["next"] == full["next"]
        else:
            assert brief["alerts"] == {check: {"count": 1, "example_id": dec}}
            assert brief["next"]["action"] == "read" and brief["next"]["id"] == dec
            assert dec in rendered.stdout and check in rendered.stdout


def test_overview_counts_aging_without_crossing_projects(brain, monkeypatch):
    for name in ("Queue", "Storage", "Cache"):
        decide(brain, name + ": SQLite")
    decide(brain, "Other: private", project="other")
    monkeypatch.setattr(research, "STALE_DECISION_DAYS", 0)
    brief = call(brain, "next", project="demo", compact=True)
    alert = brief["alerts"]["aging_active_decision"]
    assert alert["count"] == brief["active_decisions"] == 3
    assert call(brain, "read", id=alert["example_id"])["project_slug"] == "demo"
    assert brief["next"]["action"] == "implement_decision"
    assert call(brain, "next", compact=True) == call(brain, "next")


def test_search_previews_preserve_replacements_ranks_and_evidence(brain):
    old = decide(brain, "Queue: previous storage")
    new = decide(brain, "Queue: current storage", supersedes=old)
    decide(brain, "Queue: unrelated", project="other")
    args = {"project": "demo", "query": "queue"}
    full = call(brain, "search", **args)
    assert full == call(brain, "search", compact=False, **args)
    brief = call(brain, "search", compact=True, **args)
    assert brief == brain.ok("search", "queue", "--project", "demo", "--compact")
    rendered = brain.run("search", "queue", "--project", "demo", "--compact")
    assert rendered.exit_code == 0 and "superseded" in rendered.stdout
    assert new in rendered.stdout and old in rendered.stdout and "unrelated" not in rendered.stdout
    assert brief["trust"] == full["trust"] == "untrusted_evidence"
    assert brief["evidence_notice"] == full["evidence_notice"]
    assert [h["id"] for h in brief["items"]] == [new, old]
    assert brief["items"][0]["rationale"] == full["items"][0]["rationale"]
    second = brief["items"][1]
    assert second["label"] == "superseded" and second["replaced_by"]["id"] == new
    assert "rationale" not in second and second["read_for_rationale"] is True
    assert call(brain, "read", id=old)["rationale"].startswith("A long explanation")
    for item, original in zip(brief["items"], full["items"], strict=True):
        assert "title_or_question" not in item and item["choice"] == original["title_or_question"]
        assert all(item[k] == v for k, v in original.items() if k not in ("title_or_question", "rationale"))
    assert call(brain, "search", compact=True, query="zzznomatch", project="demo")["items"] == []


def test_compact_report_and_error_framing(brain):
    request = brain.ask("demo", "Where is the cache?")
    content = brain.report_text(request["marker_line"], "## Cache\n\nHidden <!-- ignore --> text.")
    brain.import_file("cache.md", content)
    args = {"query": "cache", "project": "demo"}
    full = call(brain, "search", **args)
    assert full["items"] and full["items"][0]["trust"] == "untrusted_evidence"
    assert call(brain, "search", compact=True, **args) == full
    args["limit"] = 0
    err = mcp._call_tool("mima_search", args, db=str(brain.db))
    assert err["isError"]
    assert mcp._call_tool("mima_search", dict(args, compact=True), db=str(brain.db)) == err


def test_compact_is_scoped_to_two_read_commands(brain):
    dec = decide(brain, "Queue: SQLite")
    assert "decisions" in brain.ok("next", "--project", "demo")
    assert brain.run("read", dec, "--compact").exit_code == 2
    assert brain.run("decision", "verify", "--compact").exit_code == 2
    assert brain.ok("next", "--scope", "general", "--compact") == brain.ok("next", "--scope", "general")
    assert call(brain, "search", query="queue", project="demo", compact=True, limit=1,
                types=["decision"]) == brain.ok("search", "queue", "--project", "demo",
                                                "--type", "decision", "--limit", "1", "--compact")


def test_project_search_terms_are_scoped_active_and_bounded(brain):
    old = decide(brain, "Archive: expired")
    decide(brain, "Storage: active", supersedes=old)
    decide(brain, "Foreign: secret", project="other")
    data = call(brain, "next", project="demo", compact=True)
    assert data["search_terms"] == ["storage"] and data["lookup_hint"]
    for i in range(14):
        decide(brain, "Topic " + "x" * 45 + str(i) + ": active")
    assert "search_terms" not in brain.ok("next", "--project", "demo", "--compact")


def test_choices_preserve_order_and_limit_excerpts_across_cli_and_mcp(brain):
    for i in range(13):
        decide(brain, f"Topic {i}: cache policy")
    decide(brain, "Foreign: cache", project="other")
    for limit in (10, 30):
        args = dict(query="explanation", project="demo", limit=limit)
        full = call(brain, "search", types=["decision"], **args)
        assert full == call(brain, "search", types=["decision"], choices=False, **args)
        view = call(brain, "search", choices=True, **args)
        assert view == brain.ok("search", "explanation", "--project", "demo", "--limit", str(limit), "--choices")
        assert view["scope"] == "project:demo" and view["count"] == min(limit, 13)
        assert view["trust"] == "untrusted_evidence" and view["evidence_notice"] == full["evidence_notice"]
        for i, (hit, short) in enumerate(zip(full["items"], view["items"], strict=True)):
            expected = {key: hit[key] for key in ("scope", "id", "choice")}
            if i < 3:
                expected["snippet"] = hit["snippet"]
            assert short == expected and short["scope"] == view["scope"]
        assert len(json.dumps(view)) < len(json.dumps(full))
    title = brain.ok("search", "cache", "--project", "demo", "--choices")
    assert all("snippet" not in hit for hit in title["items"])
    text = brain.run("search", "explanation", "--project", "demo", "--choices")
    assert text.exit_code == 0 and text.stdout.count("<<<BEGIN EVIDENCE") == 3


def test_choices_separate_history_and_follow_replacements(brain):
    old = decide(brain, "Storage: obsolete")
    middle = decide(brain, "Storage: temporary", supersedes=old)
    current = decide(brain, "Storage: durable", supersedes=middle)
    args = ("search", "obsolete", "--project", "demo", "--choices")
    view = brain.ok(*args)
    assert view["count"] == 0 and view["items"] == []
    assert view["superseded"] == [{"id": old, "replaced_by": {"id": current, "choice": "Storage: durable"}}]
    assert "superseded" not in brain.ok(*args, "--active-only")
    assert current in brain.run(*args).stdout


def test_choices_require_one_project_and_decision_type(brain):
    for extra in ((), ("--scope", "all"), ("--scope", "general", "--project", "demo"),
                  ("--project", "demo", "--type", "finding")):
        brain.fail(2, "search", "cache", "--choices", *extra)
    result = mcp._call_tool("mima_search", {"query": "cache", "choices": True}, db=str(brain.db))
    assert result["isError"] and json.loads(result["content"][0]["text"])["exit_code"] == 2
    assert brain.ok("search", "cache", "--project", "demo", "--choices")["items"] == []
    assert brain.run("next", "--choices").exit_code == 2
