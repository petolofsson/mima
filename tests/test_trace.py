"""Tests for `mima decision trace` (text tree, Mermaid flowchart, and JSON)."""

from __future__ import annotations


def _import_answer(brain, req_id: str, name: str, body: str, provider: str = "claude") -> str:
    content = f"{body}\n\nMima-Request: {req_id}\n"
    return brain.import_file(name, content, "--provider", provider)["report_id"]


def test_trace_empty_library(brain):
    data = brain.ok("decision", "trace", "--project", "alpha")
    assert data["scope"] == "project:alpha" and data["chains"] == []

    txt = brain.run("decision", "trace", "--project", "alpha")
    assert txt.exit_code == 0 and "No decisions recorded" in txt.stdout

    mmd = brain.run("decision", "trace", "--project", "alpha", "--format", "mermaid")
    assert mmd.exit_code == 0 and mmd.stdout.startswith("flowchart LR\n")


def test_trace_full_supersession_chain(brain):
    req1 = brain.ask("alpha", "Which background job queue?")["request_id"]
    rep1 = _import_answer(brain, req1, "q1.md", "Use Huey with SQLite.", provider="claude")
    brain.ok("decision", "review", rep1, "--finding", "Huey fits small load")
    dec1 = brain.ok(
        "decision", "add", "--project", "alpha",
        "--choice", "Job queue: Huey with SQLite",
        "--rationale", "No broker needed",
        "--report", rep1,
    )["decision_id"]
    imp1 = brain.ok(
        "decision", "implement", "--decision", dec1, "--repo", "alpha-api", "--ref", "abc1234"
    )["implementation_id"]
    ver1 = brain.ok(
        "decision", "verify", "--implementation", imp1, "--status", "pass"
    )["verification_id"]

    req2 = brain.ask("alpha", 'Scaling "queue" <v2>?')["request_id"]
    rep2 = _import_answer(brain, req2, "q2.md", "Switch to Redis.", provider="gemini")
    dec2 = brain.ok(
        "decision", "add", "--project", "alpha",
        "--choice", 'Job queue: Redis "cluster"',
        "--rationale", "Load grew",
        "--report", rep2,
        "--supersedes", dec1,
    )["decision_id"]

    # Tracing either decision shows the entire supersession chain.
    for target in (dec1, dec2):
        res = brain.ok("decision", "trace", target)
        assert len(res["chains"]) == 1
        chain = res["chains"][0]
        assert [d["id"] for d in chain["decisions"]] == [dec1, dec2]
        assert chain["decisions"][0]["status"] == "superseded"
        assert chain["decisions"][1]["status"] == "active"

    # Default text output
    txt = brain.run("decision", "trace", dec2)
    assert txt.exit_code == 0
    out = txt.stdout
    assert "Chain: job queue (project:alpha)" in out
    assert f"{dec1} [superseded]  Job queue: Huey with SQLite" in out
    assert f"from {req1}" in out and f"-> {rep1} [reviewed, claude]" in out
    assert f"{imp1}  alpha-api @ abc1234  [pass: {ver1}]" in out
    assert "▼ superseded by" in out
    assert f"{dec2} [active]  Job queue: Redis" in out
    assert f"-> {rep2} [unreviewed, gemini]" in out
    assert "(no implementation yet)" in out

    # Mermaid output
    mmd = brain.run("decision", "trace", "--project", "alpha", "--format", "mermaid")
    assert mmd.exit_code == 0
    m = mmd.stdout
    assert m.startswith("flowchart LR\n")
    assert f"{req1} --> {rep1}" in m
    assert f"{rep1} --> {dec1}" in m
    assert f"{dec1} --> {imp1}" in m
    assert f"{imp1} --> {ver1}" in m
    assert f"{dec1} -.->|superseded by| {dec2}" in m
    # Quotes and angle brackets in labels are escaped
    assert "&lt;v2&gt;" in m
    assert "'cluster'" in m

    # --format mermaid with --json includes mermaid field
    j = brain.ok("decision", "trace", dec1, "--format", "mermaid")
    assert j["mermaid"].startswith("flowchart LR\n")


def test_trace_project_filter_and_standalone_report(brain):
    rep_standalone = brain.import_file(
        "standalone.md", "Standalone note", "--project", "alpha"
    )["report_id"]
    dec_a = brain.ok(
        "decision", "add", "--project", "alpha",
        "--choice", "Cache: in-memory",
        "--rationale", "Fast",
        "--report", rep_standalone,
    )["decision_id"]
    dec_b = brain.ok(
        "decision", "add", "--project", "beta",
        "--choice", "DB: Postgres",
        "--rationale", "ACID",
    )["decision_id"]

    alpha = brain.ok("decision", "trace", "--project", "alpha")
    assert [d["id"] for c in alpha["chains"] for d in c["decisions"]] == [dec_a]
    txt_a = brain.run("decision", "trace", "--project", "alpha").stdout
    assert f"from {rep_standalone} [unreviewed] (standalone)" in txt_a

    all_chains = brain.ok("decision", "trace")
    ids = {d["id"] for c in all_chains["chains"] for d in c["decisions"]}
    assert ids == {dec_a, dec_b}


def test_trace_errors(brain):
    brain.fail(3, "decision", "trace", "dec_00000000-0000-4000-8000-000000000000")
    brain.fail(1, "decision", "trace", "not-an-id")
    brain.fail(2, "decision", "trace", "dec_00000000-0000-4000-8000-000000000000", "--project", "alpha")
