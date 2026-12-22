"""Component boundaries, diagnostic privacy and the CLI/MCP search contract."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mima import diagnostics, graph, mcp, providers, ranking
from conftest import make_repo


def test_fusion_keeps_stable_ties_and_reports_the_cap(capsys, monkeypatch):
    # Three exact report hits precede three partial decision hits. Only two
    # lower-tier hits fit under the cap, even with better lexical coverage.
    rows = [dict(item_key=k, tier=3 if k < "d" else 1, partial=k >= "d", score=-1.0)
            for k in "abcdef"]
    lexical = dict(a=1, b=2, c=3, d=4)
    vectors = dict(b=1, a=2, e=3, f=4)
    capped = set()
    page = ranking.fuse(rows, lexical, vectors, 4, capped=capped)
    assert [r["item_key"] for r in page] == list("abed")
    assert capped == {"c"}
    assert ranking.reciprocal_rank("a", lexical, vectors) == 1 / 61 + 1 / 62
    assert ranking.reciprocal_rank("e", lexical, vectors) == 1 / 63
    assert ranking.fuse(rows, lexical, vectors, 4) == page
    monkeypatch.setenv("MIMA_DEBUG", "1")
    ranking._explain(rows, page, lexical, vectors, {"e": 0.9}, 4, capped)
    summary, *events = map(json.loads, capsys.readouterr().err.splitlines())
    assert summary["returned"] == 4 and summary["candidates"] == 6
    by_id = {e["id"]: e for e in events}
    assert by_id["c"]["position"] is None and by_id["c"]["status"] == "tier_cap"
    assert by_id["f"]["status"] == "limit"
    assert by_id["e"]["vector_score"] == 0.9 and by_id["e"]["position"] == 3


def test_leads_require_a_partial_page_and_respect_original_rank():
    rows = [dict(item_key="dec_a", item_type="active_decision", partial=False)]
    lexical = {"dec_a": 1, "dec_b": 2, "dec_c": 3, "dec_d": 6}
    vectors = {"dec_c": 0.9, "dec_a": 0.5}
    semantic, displaced = [], []
    for partial in (False, True):
        rows[0]["partial"] = partial
        ranking.collect_leads(rows, lexical, vectors, list(vectors.items()), semantic, displaced)
        assert semantic == ([("dec_c", 0.9)] if partial else [])
        assert displaced == (["dec_b"] if partial else [])


def test_direct_mcp_search_preserves_scope_and_debug_is_out_of_band(brain, monkeypatch, capsys):
    start = Path.cwd()
    repo = make_repo(start / "local")
    monkeypatch.chdir(repo)
    brain.ok("setup", "project", "link", "alpha")
    for project in ("alpha", "other"):
        brain.ok("decision", "add", "--project", project, "--choice", "Exports: secretphrase",
                 "--rationale", "sensitivecontent")
    argv = ("--json", "search", "secretphrase", "--choices")
    baseline = brain.run(*argv)
    assert baseline.json["count"] == 1 and not baseline.stderr
    monkeypatch.setenv("MIMA_DEBUG", "1")
    debug = brain.run(*argv)
    assert debug.stdout == baseline.stdout
    assert "secretphrase" not in debug.stderr and "sensitivecontent" not in debug.stderr
    events = list(map(json.loads, debug.stderr.splitlines()))
    assert [e["event"] for e in events] == [
        "embedding.skipped", "search.page", "search.candidate", "search.evidence",
    ]
    assert events[0]["reason"] == "no_stored_vectors"
    assert events[2]["id"] == baseline.json["items"][0]["id"]
    assert events[2]["keyword_rank"] == 1 and events[2]["rrf"] is None
    monkeypatch.chdir(start)
    monkeypatch.setattr(mcp, "_run_cli", lambda *a, **kw: pytest.fail("unexpected CLI call"))
    monkeypatch.setattr(mcp.os, "chdir", lambda *_: pytest.fail("changed process cwd"))
    args = dict(cwd=str(repo), query="secretphrase", choices=True)
    result = mcp._call_tool("mima_search", args, db=str(brain.db))
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == debug.stderr
    assert not result["isError"] and result["content"][0]["text"] == baseline.stdout.strip()


@pytest.mark.parametrize("extra", [{"limit": 0}, {"scope": "general", "choices": True},
                                  {"types": ["report"], "choices": True}])
def test_direct_mcp_search_preserves_errors(brain, extra):
    args = dict(project="alpha", query="exports", **extra)
    flags = ["--project", "alpha"]
    for key, value in extra.items():
        flags.extend(["--type", *value] if key == "types" else
                     ["--choices"] if key == "choices" else ["--" + key, str(value)])
    cli = brain.run("--json", "search", "exports", *flags)
    result = mcp._call_tool("mima_search", args, db=str(brain.db))
    assert result["isError"] and not cli.json["ok"]
    assert result["content"][0]["text"] == cli.stdout.strip()


@pytest.mark.parametrize("stage", ["load", "encode"])
def test_failed_local_adapter_never_logs_inputs_or_exceptions(stage, monkeypatch, capsys):
    class Broken:
        def __init__(self, **options):
            if stage == "load":
                raise OSError("private path")

        def embed(self, texts):
            raise ValueError(texts)

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=Broken))
    monkeypatch.setattr(providers, "_LOCAL_MODELS", {})
    monkeypatch.setenv("MIMA_DEBUG", "1")
    monkeypatch.setenv("MIMA_EMBED_MODEL", "private model")
    monkeypatch.setenv("GEMINI_API_KEY", "private key")
    assert graph.embed_texts(["private text"], provider="local") is None
    output = capsys.readouterr().err
    assert "private" not in output
    error, batch = map(json.loads, output.splitlines())
    assert error["event"] == "embedding.error" and error["stage"] == stage
    assert batch == dict(event="embedding.batch", provider="local", count=1, success=False)


def test_broken_diagnostic_stream_has_no_effect(monkeypatch):
    def broken(*args):
        raise BrokenPipeError

    monkeypatch.setenv("MIMA_DEBUG", "1")
    monkeypatch.setattr(sys, "stderr", SimpleNamespace(write=broken))
    diagnostics.event("search.page", returned=1)
