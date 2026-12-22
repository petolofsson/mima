"""New installs, legacy libraries, provider changes and fallback across CLI/MCP."""

import json
import sqlite3

import pytest

from mima import db, graph, mcp, providers


def add(brain, choice="Ingest: validate envelopes"):
    return brain.ok("decision", "add", "--project", "app", "--choice", choice, "--rationale", "Reliability")


def vectors(texts):
    return "test-local", [graph.pack_vec([0.6, 0.8])] * len(texts)


def snapshot(brain):
    with sqlite3.connect(brain.db) as conn:
        return [conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("meta", "graph_nodes", "graph_edges", "search_items", "report_sections")]


@pytest.mark.parametrize("installed", [True, False])
def test_new_library_uses_only_local_or_keywords(brain, monkeypatch, installed):
    monkeypatch.setattr(db, "_local_installed", lambda: installed)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setattr(providers, "_embed_gemini", lambda *_: pytest.fail("accidental cloud request"))
    monkeypatch.setattr(providers, "_embed_local", vectors)
    decision = add(brain)
    expected = "local" if installed else "off"
    assert brain.ok("next", "--compact", "--project", "app")["embedding_provider"] == expected
    monkeypatch.setenv("OPENAI_API_KEY", "different")
    monkeypatch.setattr(providers, "_embed_openai_compat", lambda *_: pytest.fail("unexpected provider"))
    monkeypatch.setattr(db, "_local_installed", lambda: not installed)
    reply = mcp._call_tool("mima_search", {"query": "mailbox", "project": "app"}, db=str(brain.db))
    assert not reply["isError"]
    hits = json.loads(reply["content"][0]["text"])["items"]
    assert [item["id"] for item in hits] == ([decision["decision_id"]] if installed else [])


def test_missing_model_warns_and_recovers(brain, monkeypatch):
    monkeypatch.setattr(db, "_local_installed", lambda: True)
    monkeypatch.setattr(providers, "_embed_local", lambda _: None)
    added = add(brain)
    assert added["embedding_warning"]
    status = brain.ok("next", "--compact", "--project", "app")
    assert status["warnings"]["partial_decision_vectors"] == {"stored": 0, "total": 1, "models": 0}
    result = brain.ok("search", "envelopes", "--project", "app")
    assert result["items"][0]["id"] == added["decision_id"]
    monkeypatch.setattr(providers, "_embed_local", vectors)
    assert brain.ok("library", "reindex")["vector_nodes"] == 1
    assert "warnings" not in brain.ok("next", "--project", "app")
    monkeypatch.setenv("MIMA_EMBED_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr(providers, "_embed_openai_compat", lambda *_: pytest.fail("conflicting environment"))
    assert brain.ok("search", "envelopes", "--project", "app")["embedding_warning"]


@pytest.mark.parametrize("model,values", [
    ("different", [0.6, 0.8]), ("test-local", [1.0]), ("test-local", [-0.6, -0.8]),
])
def test_query_warns_only_for_incompatible_vectors(brain, monkeypatch, model, values):
    monkeypatch.setattr(db, "_local_installed", lambda: True)
    monkeypatch.setattr(providers, "_embed_local", vectors)
    did = add(brain)["decision_id"]
    monkeypatch.setattr(providers, "_embed_local", lambda texts: (model, [graph.pack_vec(values)] * len(texts)))
    result = brain.ok("search", "envelopes", "--project", "app")
    assert result["items"][0]["id"] == did
    incompatible = model != "test-local" or len(values) != 2
    assert ("embedding_warning" in result) == incompatible
    add(brain, "Export: compress archives")
    status = brain.ok("next", "--compact", "--project", "app")
    assert ("warnings" in status) == incompatible


@pytest.mark.parametrize("broken", [None, [], [0.0], [float("nan")], [float("inf")], [1.0]])
def test_switch_rolls_back_after_partial_rebuild(brain, monkeypatch, broken):
    add(brain)
    add(brain, "Export: compress archives")
    old = snapshot(brain)
    calls = []

    def interrupted(texts):
        calls.append(texts)
        if len(calls) <= 2:
            return vectors(texts)
        return None if broken is None else ("test-local", [graph.pack_vec(broken)])

    monkeypatch.setattr(providers, "_embed_local", interrupted)
    brain.fail(1, "library", "reindex", "--provider", "local")
    brain.fail(1, "library", "reindex", "--all", "--provider", "local")
    assert len(calls) == 3 and snapshot(brain) == old


def test_switch_empty_legacy_library_then_disable(brain, monkeypatch):
    brain.ok("next")
    with sqlite3.connect(brain.db) as conn:
        conn.execute("DELETE FROM meta WHERE key='embedding_provider'")
    monkeypatch.setattr(db, "_local_installed", lambda: True)
    assert "embedding_provider" not in brain.ok("next")
    monkeypatch.setattr(providers, "_embed_local", vectors)
    monkeypatch.setenv("MIMA_NO_EMBED", "1")
    brain.fail(1, "library", "reindex", "--provider", "local", "--all")
    monkeypatch.delenv("MIMA_NO_EMBED")
    assert brain.ok("library", "reindex", "--provider", "local", "--all")["embedding_provider"] == "local"
    add(brain)
    old = snapshot(brain)
    assert brain.ok("library", "reindex", "--provider", "off")["embedding_provider"] == "off"
    assert old[1:] == snapshot(brain)[1:]
    assert not brain.ok("search", "mailbox", "--project", "app")["items"]
