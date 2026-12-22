"""Measure equal-model partial and full search on detached copies. Use the local extra offline."""

import argparse
import json
import os
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path
from unittest.mock import patch

from audit_records import snapshot
from mima import graph, index, maintenance

MODEL = "BAAI/bge-small-en-v1.5"


def pairs(db):
    last = {}
    for key, project, title in db.execute(
        "SELECT id,project_slug,choice FROM decisions WHERE status='active' ORDER BY id"
    ):
        terms = index.query_terms(title)[:3]
        if len(terms) >= 2:
            if project in last:
                prev, words = last[project]
                yield project, " ".join(words + terms), {prev, key}
            last[project] = key, terms


def linked_cases(db):
    """Use known active links for labels. Group identical wording before scoring."""
    sources = {
        "finding": """
            SELECT d.project_slug, d.id, json_extract(r.digest_json, '$.findings[0]')
            FROM decisions d JOIN decision_evidence e ON e.decision_id=d.id
            JOIN reports r ON r.id=e.report_id
            WHERE d.status='active' AND r.review_state='reviewed'""",
        "notes": """
            SELECT d.project_slug, d.id, i.notes
            FROM decisions d JOIN implementations i ON i.decision_id=d.id
            WHERE d.status='active'""",
    }
    for name, sql in sources.items():
        queries, prefixes = defaultdict(set), defaultdict(set)
        for project, key, body in db.execute(sql):
            terms = index.query_terms(body or "")
            if not terms or (name == "notes" and len(terms) < 4):
                continue
            queries[project, " ".join(terms[:8])].add(key)
            prefixes[project, " ".join(terms[:3])].add(key)
        single = [(p, q, ids) for (p, q), ids in sorted(prefixes.items()) if len(ids) == 1]
        yield name, [(p, q, ids) for (p, q), ids in queries.items()]
        yield name + "_pairs", [(p, a + " " + b, x | y)
                                 for (p, a, x), (p2, b, y) in zip(single, single[1:])
                                 if p == p2 and x != y]


def measure(db, cases, vectors):
    counts = Counter()
    elapsed = []

    def embed(texts):
        query, = texts
        return (MODEL, [vectors[query]]) if vectors else None

    with patch.object(graph, "embed_texts", embed):
        for project, query, required in cases:
            options = dict(project=project, types=("decision",), limit=3, scope=None, tags=())
            start = time.perf_counter()
            hints = dict(semantic=[], displaced=[])
            hits = index.search(db, query, **hints, **options)
            extra = index.decision_matches(db, query, hits, **hints, **options)
            elapsed.append(1000 * (time.perf_counter() - start))
            assert all(i["scope"] == "project:" + project for i in hits + extra)
            first = {i["id"] for i in hits}
            pointers = {i["id"] for i in extra}
            assert not first & pointers and len(pointers) <= 3
            counts["queries"] += 1
            counts["targets"] += len(required)
            counts["visible"] += len(required & (first | pointers))
            counts["both_ranked"] += required <= first
            counts["both_visible"] += required <= first | pointers
            counts["pointers"] += len(pointers)
            counts["on_target"] += len(required & pointers)
    return dict(counts, median_ms=round(statistics.median(elapsed), 2) if elapsed else None)


def compare(original, complete, links=False):
    # Avoid sending private searches to a configured cloud provider.
    from fastembed import TextEmbedding

    model = TextEmbedding(MODEL, threads=4, local_files_only=True)
    source = snapshot(original)
    db = snapshot(complete or original)
    if complete is None:
        # Never invoke provider selection on a private library. Rebuild only
        # the in-memory clone and use the explicitly loaded local model.
        def local(texts):
            inputs = [text[:graph.MAX_EMBED_CHARS] for text in texts]
            return MODEL, [graph.pack_vec(v.tolist()) for v in model.embed(inputs)]

        with patch.object(graph, "embed_texts", local):
            start = time.perf_counter()
            result = maintenance.reindex(db, all_items=True)
            print("rebuild", json.dumps(result), round(time.perf_counter() - start, 2), flush=True)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = "SELECT node_key FROM graph_nodes"
    if set(map(tuple, db.execute(rows))) != set(map(tuple, source.execute(rows))):
        raise ValueError("Both inputs must represent the same library")
    if db.execute("SELECT 1 FROM graph_nodes WHERE embed_model IS NOT ? OR vec IS NULL OR length(vec)!=1536",
                  (MODEL,)).fetchone():
        raise ValueError("Expected complete local embeddings")
    groups = dict(linked_cases(db)) if links else {"": list(pairs(db))}

    def report(mode, vectors):
        for name, cases in groups.items():
            label = f"{mode}_{name}" if name else mode
            print(label, json.dumps(measure(db, cases, vectors)), flush=True)

    queries = list(dict.fromkeys(q for cases in groups.values() for _, q, _ in cases))
    if not queries:
        raise ValueError("No matching probes in the supplied library")
    start = time.perf_counter()
    vectors = {q: graph.pack_vec(v.tolist()) for q, v in zip(queries, model.embed(queries), strict=True)}
    print("batch_query_seconds", round(time.perf_counter() - start, 2), flush=True)
    report("keyword", {})
    report("full", vectors)
    db.executemany("UPDATE graph_nodes SET vec=NULL WHERE node_key=?",
                   source.execute(rows + " WHERE vec IS NULL"))
    report("partial", vectors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("complete", type=Path, nargs="?", help="optional prebuilt local copy")
    parser.add_argument("--links", action="store_true", help="probe reviewed findings and implementation notes")
    args = parser.parse_args()
    os.environ["HF_HUB_OFFLINE"] = "1"
    compare(args.original, args.complete, args.links)
