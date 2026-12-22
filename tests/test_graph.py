"""Tests for section-level FTS5, weighted vector graph, and v3->v4 upgrade."""

from __future__ import annotations

import io
import json
import sqlite3

from mima import SCHEMA_VERSION, graph, providers


def test_search_returns_matching_sections_with_offsets(brain):
    req = brain.ask("alpha", "Queue options?")["request_id"]
    body = (
        "# Background Queues\n\nIntro.\n\n"
        "## Retry Backoff\n\nExponential backoff avoids thundering herds.\n\n"
        "## Dead Letter Queue\n\nInspect failed jobs manually.\n"
    )
    rep = brain.import_file("queues.md", brain.report_text(f"Mima-Request: {req}", body))["report_id"]

    hits = brain.ok("search", "thundering herds", "--project", "alpha")["items"]
    assert hits and hits[0]["id"] == rep
    secs = hits[0]["matching_sections"]
    assert secs == [{"heading": "## Retry Backoff", "offset": body.index("## Retry Backoff") + len(f"Mima-Request: {req}\n\n")}]


def test_weighted_vector_graph_semantic_recall_and_related_edges(brain, monkeypatch):
    # Deterministic 3-d embeddings:
    # auth/login/oauth axis = [1, 0, 0]; database/sqlite axis = [0, 1, 0]; unrelated = [0, 0, 1]
    def fake_embed(texts, **kwargs):
        vecs = []
        for t in texts:
            low = t.lower()
            if any(w in low for w in ("auth", "oauth", "login", "credentials", "jwt")):
                vecs.append(graph.pack_vec([1.0, 0.0, 0.0]))
            elif any(w in low for w in ("sqlite", "wal", "database")):
                vecs.append(graph.pack_vec([0.0, 1.0, 0.0]))
            else:
                vecs.append(graph.pack_vec([0.0, 0.0, 1.0]))
        return ("test-embed", vecs)

    monkeypatch.setattr(graph, "embed_texts", fake_embed)

    r1 = brain.ask("alpha", "How should users sign in?")["request_id"]
    rep1 = brain.import_file(
        "oauth.md",
        brain.report_text(f"Mima-Request: {r1}", "# OAuth Flow\n\nUse short-lived JWT tokens.\n"),
    )["report_id"]
    dec1 = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "Login: use OAuth + JWT", "--rationale", "Stateless user sign-in", "--report", rep1,
    )["decision_id"]

    r2 = brain.ask("alpha", "Storage engine?")["request_id"]
    brain.import_file(
        "db.md",
        brain.report_text(f"Mima-Request: {r2}", "# SQLite\n\nEnable WAL mode.\n"),
    )

    # Query "authentication credentials" shares NO keywords with "Login: use OAuth + JWT",
    # so only vector similarity finds dec1 & rep1!
    hits = brain.ok("search", "authentication credentials", "--project", "alpha")["items"]
    assert hits and hits[0]["id"] == dec1
    assert hits[0]["matched"] == "semantic"
    assert hits[0]["vector_score"] == 1.2  # 1.0 cosine * 1.2 active_decision weight

    # 1-hop graph neighbors: dec1 cites rep1 AND has a weighted similar_to edge to rep1.
    dec_read = brain.ok("read", dec1)
    rel_kinds = {(r["id"], r["kind"]) for r in dec_read["related"]}
    assert (rep1, "cites") in rel_kinds
    assert any(k == "similar_to" and (i == rep1 or i.startswith(f"sec:{rep1}:")) for i, k in rel_kinds)


def test_semantic_filters_precede_result_limit(brain, monkeypatch):
    def embed(texts, **kwargs):
        # The report outranks the decision until the type or tag filter applies.
        return "fixture", [graph.pack_vec([0.5, 0.866] if "Queue" in t else [1, 0]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    dec = brain.ok("decision", "add", "--project", "alpha", "--choice", "Queue: SQLite",
                   "--rationale", "Simple")["decision_id"]
    brain.import_file("source.md", "# Storage\n\nScratch report.", "--project", "alpha")
    for args in (("--type", "decision"), ("--tag", "queue")):
        for limit in ("1", "2"):
            hits = brain.ok("search", "satellites", "--project", "alpha", *args, "--limit", limit)["items"]
            assert [(hit["id"], hit["matched"]) for hit in hits] == [(dec, "semantic")]


def test_active_only_excludes_superseded_before_semantic_limit(brain, monkeypatch):
    def embed(texts, **kwargs):
        return "fixture", [graph.pack_vec([0.1, 0.995] if "current" in t else [1, 0]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    old = brain.ok("decision", "add", "--project", "alpha", "--choice", "Queue: legacy",
                   "--rationale", "Simple")["decision_id"]
    new = brain.ok("decision", "add", "--project", "alpha", "--choice", "Queue: current",
                   "--rationale", "Updated", "--supersedes", old)["decision_id"]
    hits = brain.ok("search", "satellites", "--project", "alpha", "--active-only", "--limit", "1")["items"]
    assert [hit["id"] for hit in hits] == [new]


def test_section_match_uses_parent_filters_and_cross_model_citation_survives(brain, monkeypatch):
    model = "first"

    def embed(texts, **kwargs):
        return model, [graph.pack_vec([1, 0] if "quasar" in t or t == "satellites" else [0, 1]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    rep = brain.import_file("storage.md", "# Storage\n\n## Backup\n\nquasar\n\nMima-Tags: archive\n",
                            "--project", "alpha")["report_id"]
    brain.ok("decision", "review", rep, "--input", "-",
             input='{"findings": ["Store a backup"], "uncertainties": [], "citations": []}')
    hits = brain.ok("search", "satellites", "--project", "alpha", "--type", "finding",
                    "--tag", "archive", "--limit", "1")["items"]
    assert [(h["id"], h["vector_score"]) for h in hits] == [(rep, 0.9)]
    model = "second"
    dec = brain.ok("decision", "add", "--project", "alpha", "--choice", "Backups: keep two",
                   "--rationale", "Redundancy", "--report", rep)["decision_id"]
    assert [(r["id"], r["kind"]) for r in brain.ok("read", dec)["related"]] == [(rep, "cites")]


def test_model_change_isolates_semantic_matches_and_preserves_keywords(brain, monkeypatch):
    model = "first"
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: (model, [graph.pack_vec([1, 0])] * len(texts)))
    old = brain.ok("decision", "add", "--project", "alpha", "--choice", "Queue: SQLite",
                   "--rationale", "Simple")["decision_id"]
    model = "second"
    assert brain.ok("search", "satellites", "--project", "alpha")["items"] == []
    assert brain.ok("search", "SQLite", "--project", "alpha")["items"][0]["id"] == old
    conflict = brain.fail(4, "decision", "add", "--project", "alpha", "--choice", "Queue: Redis",
                          "--rationale", "Alternative")
    assert conflict["error"]["code"] == "possible_replacement"
    # Equal coordinates from another model must not trigger possible_replacement.
    new = brain.ok("decision", "add", "--project", "alpha", "--choice", "Astronomy: observe stars",
                   "--rationale", "Independent")["decision_id"]
    assert [r["id"] for r in brain.ok("search", "satellites", "--project", "alpha")["items"]] == [new]
    with sqlite3.connect(brain.db) as db:
        assert not db.execute("SELECT 1 FROM graph_edges WHERE kind = 'similar_to'").fetchone()
        # An older library can already contain an incompatible edge.
        db.execute("INSERT INTO graph_edges VALUES (?, ?, 'similar_to', 1)", (new, old))
    assert not brain.ok("read", new).get("related")
    with sqlite3.connect(brain.db) as db:
        assert db.execute("SELECT 1 FROM graph_edges WHERE kind = 'similar_to'").fetchone()


def test_v3_to_v4_upgrade_backfills_sections_and_graph(brain):
    req = brain.ask("alpha", "How should schema upgrades work?")["request_id"]
    rep = brain.import_file(
        "up.md",
        brain.report_text(f"Mima-Request: {req}", "## Section One\n\nRun transactional SQLite migration.\n"),
    )["report_id"]
    dec = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "Migration: transactional", "--rationale", "Verify v4 backfill", "--report", rep,
    )["decision_id"]

    raw = sqlite3.connect(brain.db)
    raw.execute("DELETE FROM report_sections")
    raw.execute("DELETE FROM sections_fts")
    raw.execute("DELETE FROM graph_nodes")
    raw.execute("DELETE FROM graph_edges")
    raw.execute("PRAGMA user_version = 3")
    raw.commit()
    raw.close()

    # Next CLI call triggers ensure_schema() upgrade 3 -> 4.
    hits = brain.ok("search", "transactional SQLite migration", "--project", "alpha")["items"]
    assert any(h["id"] == rep and h.get("matching_sections") for h in hits)
    assert any(r["id"] == rep and r["kind"] == "cites" for r in brain.ok("read", dec)["related"])

    raw = sqlite3.connect(brain.db)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    raw.close()


def test_embed_ollama_rejects_non_http_schemes():
    assert providers._embed_ollama(["hello"], "file:///etc/passwd") is None
    assert providers._embed_openai_compat(["hello"], "file:///etc/passwd", "sk-test") is None


def test_gemini_allows_more_time_for_report_batches(monkeypatch):
    timeouts = []

    def fake_urlopen(request, *, timeout):
        timeouts.append(timeout)
        requests = json.loads(request.data)["requests"]
        embeddings = [{"values": [1.0, 0.0]} for _ in requests]
        return io.BytesIO(json.dumps({"embeddings": embeddings}).encode())

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    assert providers._embed_gemini(["title", "section"], "test-key") is not None
    assert providers._embed_gemini(["query"], "test-key") is not None
    assert timeouts == [15.0, 4.0]


def test_embed_local_fastembed_provider(monkeypatch):
    import sys
    import types

    class FakeTextEmbedding:
        def __init__(self, model_name: str, cache_dir: str):
            self.model_name = model_name

        def embed(self, texts):
            return [[1.0, 0.0, 0.0] for _ in texts]

    fake_mod = types.SimpleNamespace(TextEmbedding=FakeTextEmbedding)
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)
    monkeypatch.setenv("MIMA_EMBED_PROVIDER", "local")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("MIMA_EMBED_URL", raising=False)
    graph._LOCAL_MODELS.clear()

    res = graph.embed_texts(["hello"])
    assert res is not None
    model, vecs = res
    assert model == "BAAI/bge-small-en-v1.5"
    assert len(vecs) == 1 and graph.cosine(vecs[0], graph.pack_vec([1.0, 0.0, 0.0])) == 1.0


def test_defang_external_images_and_semantic_duplicate_decision(brain, monkeypatch):
    from mima.framing import sanitise_text

    cleaned = sanitise_text("Look: ![exfil](https://evil.example/leak?x=1) and ![](http://a.test/p.png)")
    assert "evil.example" not in cleaned and "a.test" not in cleaned
    assert "[removed external image: exfil]" in cleaned and "[removed external image]" in cleaned

    def fake_embed(texts, **kwargs):
        vecs = []
        for t in texts:
            if any(w in t.lower() for w in ("auth", "oauth", "login")):
                vecs.append(graph.pack_vec([1.0, 0.0]))
            else:
                vecs.append(graph.pack_vec([0.0, 1.0]))
        return ("test-embed", vecs)

    monkeypatch.setattr(graph, "embed_texts", fake_embed)
    brain.ok("decision", "add", "--project", "alpha", "--actor", "claude",
             "--choice", "Sign-in: use OAuth tokens", "--rationale", "Stateless")
    # Different subject and different words, but semantically identical vector -> possible_replacement!
    err = brain.fail(4, "decision", "add", "--project", "alpha", "--actor", "claude",
                     "--choice", "Authentication: adopt login flow", "--rationale", "Same idea")
    assert err["error"]["code"] == "possible_replacement"


def test_library_reindex_and_next_aging_nudges(brain, monkeypatch):
    req = brain.ask("alpha", "Queue?")["request_id"]
    rep = brain.import_file("q.md", brain.report_text(f"Mima-Request: {req}", "# Huey\n\nUse Huey.\n"))["report_id"]
    dec = brain.ok("decision", "add", "--project", "alpha", "--actor", "claude",
                   "--choice", "Queue: Huey", "--rationale", "Simple", "--report", rep)["decision_id"]

    # Backdate report, implementation, and decision to trigger aging nudges.
    imp = brain.ok("decision", "implement", "--decision", dec, "--repo", "alpha", "--ref", "abc")["implementation_id"]
    raw = sqlite3.connect(brain.db)
    raw.execute("UPDATE reports SET imported_at = '2026-01-01T00:00:00Z' WHERE id = ?", (rep,))
    raw.execute("UPDATE implementations SET created_at = '2026-01-01T00:00:00Z' WHERE id = ?", (imp,))
    raw.execute("DROP TRIGGER IF EXISTS trg_decisions_record_immutable")
    raw.execute("UPDATE decisions SET created_at = '2026-01-01T00:00:00Z' WHERE id = ?", (dec,))
    raw.commit()
    raw.close()

    nxt = brain.ok("next", "--project", "alpha")
    kinds = {a["kind"] for a in nxt["aging"]}
    assert kinds == {"unreviewed_report", "unverified_implementation", "active_decision"}
    assert "Aging / unresolved:" in brain.run("next", "--project", "alpha").stdout

    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: ("test-embed", [graph.pack_vec([1.0, 0.0]) for _ in texts]))
    re = brain.ok("library", "reindex")
    assert re["reports_reindexed"] == 1 and re["decisions_reindexed"] == 1
    assert re["vector_nodes"] >= 2
    # Second run without --all finds 0 missing vectors.
    re2 = brain.ok("library", "reindex")
    assert re2["reports_reindexed"] == 0 and re2["decisions_reindexed"] == 0
    # --all re-embeds everything.
    re_all = brain.ok("library", "reindex", "--all")
    assert re_all["reports_reindexed"] == 1 and re_all["decisions_reindexed"] == 1


def test_offline_review_and_reindex_keep_section_vectors(brain, monkeypatch):
    def embed(texts, **kwargs):
        return "fixture", [graph.pack_vec([1., 0.] if "nebula" in t else [0., 1.]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    req = brain.ask("alpha", "How is the cache keyed?")
    rep = brain.import_file("cached.md", brain.report_text(req["marker_line"], "## Details\nnebula"))["report_id"]

    def vectors():
        with sqlite3.connect(brain.db) as db:
            return db.execute("""SELECT node_key, vec, embed_model FROM graph_nodes
                WHERE node_type='section' ORDER BY node_key""").fetchall()

    initial = vectors()
    assert len(initial) == 1 and initial[0][1] == graph.pack_vec([1., 0.])
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: None)
    brain.ok("decision", "review", rep, "--finding", "Cache built.")
    assert vectors() == initial
    brain.ok("library", "reindex", "--all")
    assert vectors() == initial
    monkeypatch.setattr(graph, "embed_texts", embed)
    assert brain.ok("search", "nebula", "--project", "alpha")["items"][0]["id"] == rep
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: ("changed", [graph.pack_vec([0., 1.])] * len(texts)))
    brain.ok("library", "reindex", "--all")
    assert vectors() == [(initial[0][0], graph.pack_vec([0., 1.]), "changed")]


def test_changed_section_drops_stale_vector_and_links(brain, monkeypatch):
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: ("fixture", [graph.pack_vec([1.])] * len(texts)))
    req = brain.ask("alpha", "Question")
    rep = brain.import_file("doc.md", brain.report_text(req["marker_line"], "## A\nFirst\n## B\nSecond"))["report_id"]
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: None)
    monkeypatch.setattr(graph, "extract_sections", lambda content: [
        {"heading": "## A", "level": 2, "offset": content.index("## A"), "body": "Changed segment"}])
    with sqlite3.connect(brain.db) as db:
        keys = [r[0] for r in db.execute("SELECT node_key FROM graph_nodes WHERE node_type='section'")]
        assert len(keys) == 2
        db.executemany("INSERT OR REPLACE INTO graph_edges VALUES (?, ?, 'similar_to', 1.)",
                       [(rep, key) for key in keys])
    brain.ok("library", "reindex", "--all")
    with sqlite3.connect(brain.db) as db:
        assert db.execute("SELECT vec FROM graph_nodes WHERE node_type='section'").fetchall() == [(None,)]
        assert not db.execute("SELECT 1 FROM graph_edges WHERE kind='similar_to'").fetchone()


def test_reindex_repairs_only_missing_children_under_embedded_report(brain, monkeypatch):
    original = graph.pack_vec([1., 0.])
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: ("model", [original] * len(texts)))
    req = brain.ask("alpha", "Cache?")
    body = "## Intact\nKeep\n## Missing\nRecover"
    rep = brain.import_file("q.md", brain.report_text(req["marker_line"], body))["report_id"]
    with sqlite3.connect(brain.db) as db:
        keys = [r[0] for r in db.execute("SELECT node_key FROM graph_nodes WHERE node_type='section'")]
        missing = max(keys, key=lambda k: int(k.split(":")[-1]))
        db.execute("UPDATE graph_nodes SET vec=NULL WHERE node_key=?", (missing,))
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: None)
    offline = brain.ok("library", "reindex")
    assert offline["vector_nodes"] == 2 and offline["missing_vectors"] == {"section": 1}

    def repair(texts, **kwargs):
        assert len(texts) == 1 and "Recover" in texts[0] and "Keep" not in texts[0]
        return "model", [graph.pack_vec([0., 1.])]

    monkeypatch.setattr(graph, "embed_texts", repair)
    result = brain.ok("library", "reindex")
    assert "missing_vectors" not in result
    assert result["reports_reindexed"] == 1 and result["vector_nodes"] == 3
    assert brain.ok("library", "reindex")["reports_reindexed"] == 0
    with sqlite3.connect(brain.db) as db:
        vectors = dict(db.execute("SELECT node_key, vec FROM graph_nodes"))
    assert vectors[rep] == original and vectors[missing] != original
    assert all(vectors[k] == original for k in keys if k != missing)


def test_explicit_local_never_uses_cloud_credentials(monkeypatch):
    monkeypatch.setenv("MIMA_EMBED_PROVIDER", " local ")
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("MIMA_EMBED_URL", "https://example.invalid/embeddings")
    monkeypatch.delenv("MIMA_NO_EMBED", raising=False)
    calls = []

    def unexpected(*args):
        raise AssertionError("explicit local provider contacted another backend")

    for name in ("_embed_gemini", "_embed_openai_compat", "_embed_ollama"):
        monkeypatch.setattr(providers, name, unexpected)
    monkeypatch.setattr(providers, "_embed_local", lambda texts: calls.append(texts))
    assert graph.embed_texts(["offline"]) is None
    monkeypatch.setenv("MIMA_NO_EMBED", "1")
    assert graph.embed_texts(["disabled"]) is None
    assert calls == [["offline"]]


def test_empty_filtered_vector_scan_skips_provider(brain, monkeypatch):
    monkeypatch.setattr(graph, "embed_texts", lambda ts, **kwargs: ("demo", [graph.pack_vec([1.])] * len(ts)))
    brain.import_file("doc.md", "# Ice\nMelting", "--project", "alpha")

    def unexpected(*args):
        raise AssertionError("no eligible vector in this scope")

    monkeypatch.setattr(graph, "embed_texts", unexpected)
    for args in (("--project", "alpha", "--type", "decision"), ("--scope", "general"),
                 ("--project", "alpha", "--tag", "absent")):
        assert not brain.ok("search", "forest", *args)["items"]


def test_reindex_reports_failed_refresh_and_does_not_repeat_linked_decisions(brain, monkeypatch):
    calls = []

    def embed(texts, **kwargs):
        calls.append(texts)
        return "fixture", [graph.pack_vec([1., 0.])] * len(texts)

    monkeypatch.setattr(graph, "embed_texts", embed)
    rep = brain.import_file("doc.md", "# Ice\nGlacier", "--project", "alpha")["report_id"]
    brain.ok("decision", "add", "--project", "alpha", "--choice", "Paths: closed",
             "--rationale", "Weather", "--report", rep)
    calls.clear()
    assert "items_without_new_vectors" not in brain.ok("library", "reindex", "--all")
    assert len(calls) == 2
    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: None)
    result = brain.ok("library", "reindex", "--all")
    assert result["items_without_new_vectors"] == 2
    assert result["vector_nodes"] == 3 and "missing_vectors" not in result
    assert "No new vectors for 2" in brain.run("library", "reindex", "--all").stdout
