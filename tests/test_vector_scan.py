"""An exact scan must preserve scores while preparing each query just once."""

import math
import sqlite3

from mima import graph


def test_prepared_cosine_matches_pairwise_formula():
    vectors = [[], [0.0, 0.0], [1.0, -2.0], [2.0, 1.0], [-4.5, 6.25], [0.5]]
    for a in vectors:
        score = graph._cosine_against(graph.pack_vec(a))
        for b in vectors:
            scale = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
            expected = sum(x * y for x, y in zip(a, b)) / scale if scale and len(a) == len(b) else 0.0
            assert score(graph.pack_vec(b)) == expected
            assert graph.cosine(graph.pack_vec(a), graph.pack_vec(b)) == expected


def test_scan_prepares_each_query_once_and_keeps_best_section(monkeypatch):
    queries = [graph.pack_vec([3.0, 4.0]), graph.pack_vec([-3.0, -4.0])]
    monkeypatch.setattr(graph, "embed_texts", lambda texts: ("demo", [queries[int(texts[0])]]))
    decoded = []
    unpack = graph.unpack_vec

    def track(blob):
        if blob in queries:
            decoded.append(blob)
        return unpack(blob)

    monkeypatch.setattr(graph, "unpack_vec", track)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.execute("CREATE TABLE meta(key, value)")
        db.execute("CREATE TABLE graph_nodes(node_key, node_type, weight, vec, embed_model)")
        for i, vector in enumerate(([1.0, 0.0], [0.0, 1.0], [0.0], [0.0, 0.0])):
            db.execute("INSERT INTO graph_nodes VALUES (?, 'section', 0.9, ?, 'demo')",
                       (f"sec:rep_demo:{i}", graph.pack_vec(vector)))
        assert graph.vector_scores(db, "0") == {"rep_demo": 0.8 * 0.9}
        assert graph.vector_scores(db, "1") == {}
        assert decoded == queries
    finally:
        db.close()
