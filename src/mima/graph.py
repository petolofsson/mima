"""Section-level FTS5 indexing and weighted vector graph in SQLite."""

import array
import math
import sqlite3
from collections.abc import Callable
from typing import Any

from mima import diagnostics
from mima.markers import decode
# Retain the graph API used by offline evaluation tools.
from mima.providers import (
    EMBED_TIMEOUT_S as EMBED_TIMEOUT_S,
    GEMINI_BATCH_TIMEOUT_S as GEMINI_BATCH_TIMEOUT_S,
    MAX_EMBED_CHARS as MAX_EMBED_CHARS,
    PROVIDERS as PROVIDERS,
    _LOCAL_MODELS as _LOCAL_MODELS,
    embed_texts,
    pack_vec as pack_vec,
)
from mima.util import now_iso, truncate

NODE_WEIGHTS = {
    "active_decision": 1.2,
    "finding": 1.0,
    "unreviewed_report": 0.85,
    "section": 0.9,
    "superseded_decision": 0.35,
}
SIMILARITY_THRESHOLD = 0.72
MAX_SIMILAR_EDGES = 5


def unpack_vec(blob: bytes) -> array.array:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def _cosine_against(a_blob: bytes) -> Callable[[bytes], float]:
    """Unpack and measure the fixed vector once per scan, preserving arithmetic order."""
    a = unpack_vec(a_blob)
    na = math.sqrt(sum(x * x for x in a))

    def score(b_blob: bytes) -> float:
        b = unpack_vec(b_blob)
        if len(a) != len(b) or na == 0.0:
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        nb = math.sqrt(sum(y * y for y in b))
        return dot / (na * nb) if nb else 0.0

    return score


def cosine(a_blob: bytes, b_blob: bytes) -> float:
    return _cosine_against(a_blob)(b_blob)


def saved_provider(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key='embedding_provider'").fetchone()
    return row[0] if row else None


def embed_for(conn: sqlite3.Connection, texts: list[str]) -> tuple[str, list[bytes]] | None:
    """Resolve per library on each operation, including inside a provider switch."""
    provider = saved_provider(conn)
    if provider is None:
        return embed_texts(texts)  # Existing libraries retain environment-based selection.
    result = embed_texts(texts, provider=provider)
    if result is not None:
        model, vectors = result
        if (model and len(vectors) == len(texts) and len({len(v) for v in vectors}) == 1
                and all(any(values := unpack_vec(v)) and all(map(math.isfinite, values)) for v in vectors)):
            return result
        diagnostics.event("embedding.skipped", reason="invalid_batch")
    if provider != "off" and texts and hasattr(conn, "embedding_warning"):
        conn.embedding_warning = "Embeddings unavailable. Check provider settings and run library reindex for gaps."
    return None


def extract_sections(content: str) -> list[dict[str, Any]]:
    """Split Markdown content into heading-addressed sections."""
    from mima.research import headings

    found = headings(content)
    if not found:
        return [{"heading": "", "level": 0, "offset": 0, "body": content.strip()}]
    sections: list[dict[str, Any]] = []
    for i, (lvl, txt, start) in enumerate(found):
        end = found[i + 1][2] if i + 1 < len(found) else len(content)
        sections.append({
            "heading": f"{'#' * lvl} {txt}",
            "level": lvl,
            "offset": start,
            "body": content[start:end].strip(),
        })
    return sections


def invalidate_vector(conn: sqlite3.Connection, key: str) -> None:
    """A changed input must be retried even when the embedder is offline."""
    conn.execute("UPDATE graph_nodes SET vec=NULL, embed_model=NULL WHERE node_key=?", (key,))
    conn.execute("DELETE FROM graph_edges WHERE kind='similar_to' AND (src_key=? OR dst_key=?)", (key, key))


def _upsert_node(
    conn: sqlite3.Connection,
    *,
    node_key: str,
    node_type: str,
    scope: str,
    project_slug: str | None,
    weight: float,
    vec: bytes | None,
    embed_model: str | None,
) -> None:
    now = now_iso()
    if conn.execute(
        """SELECT 1 FROM graph_nodes WHERE node_key=? AND
           (weight != ? OR (? IS NOT NULL AND (vec IS NOT ? OR embed_model IS NOT ?)))""",
        (node_key, weight, vec, vec, embed_model),
    ).fetchone():
        conn.execute("DELETE FROM graph_edges WHERE kind='similar_to' AND dst_key=?", (node_key,))
    if vec is not None:
        conn.execute(
            """INSERT INTO graph_nodes(node_key, node_type, scope, project_slug, weight, vec, embed_model, updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(node_key) DO UPDATE SET
                 node_type=excluded.node_type, scope=excluded.scope, project_slug=excluded.project_slug,
                 weight=excluded.weight, vec=excluded.vec, embed_model=excluded.embed_model, updated_at=excluded.updated_at""",
            (node_key, node_type, scope, project_slug, weight, vec, embed_model, now),
        )
    else:
        conn.execute(
            """INSERT INTO graph_nodes(node_key, node_type, scope, project_slug, weight, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(node_key) DO UPDATE SET
                 node_type=excluded.node_type, scope=excluded.scope, project_slug=excluded.project_slug,
                 weight=excluded.weight, updated_at=excluded.updated_at""",
            (node_key, node_type, scope, project_slug, weight, now),
        )


def _refresh_similar_edges(
    conn: sqlite3.Connection,
    *,
    node_key: str,
    scope: str,
    project_slug: str | None,
    vec: bytes,
) -> None:
    conn.execute("DELETE FROM graph_edges WHERE src_key = ? AND kind = 'similar_to'", (node_key,))
    rows = conn.execute(
        """SELECT node_key, weight, vec FROM graph_nodes
           WHERE node_key != ? AND vec IS NOT NULL
           AND embed_model = (SELECT embed_model FROM graph_nodes WHERE node_key = ?)
           AND (scope = 'personal' OR project_slug = ?)""",
        (node_key, node_key, project_slug),
    ).fetchall()
    scored: list[tuple[float, str]] = []
    score = _cosine_against(vec)
    for r in rows:
        sim = score(r["vec"])
        if sim >= SIMILARITY_THRESHOLD:
            scored.append((round(sim * float(r["weight"]), 4), r["node_key"]))
    scored.sort(reverse=True)
    for w, dst in scored[:MAX_SIMILAR_EDGES]:
        conn.execute(
            "INSERT OR REPLACE INTO graph_edges(src_key, dst_key, kind, weight) VALUES (?,?, 'similar_to', ?)",
            (node_key, dst, w),
        )


def rebuild_similar_edges(conn: sqlite3.Connection) -> None:
    """Build against one complete generation, independent of vector insertion order."""
    conn.execute("DELETE FROM graph_edges WHERE kind='similar_to'")
    for key, scope, project, vec in conn.execute(
        "SELECT node_key, scope, project_slug, vec FROM graph_nodes WHERE node_type!='section' AND vec IS NOT NULL"
    ):
        _refresh_similar_edges(conn, node_key=key, scope=scope, project_slug=project, vec=vec)


def sync_report_graph(conn: sqlite3.Connection, rep: sqlite3.Row, *, title: str, meta_text: str, embed: bool = True,
                      refresh_edges: bool = True) -> bool:
    """Update report_sections, sections_fts, graph_nodes, and graph_edges for one report."""
    rep_id = rep["id"]
    content = decode(rep["raw_bytes"])
    sections = extract_sections(content)

    # Report bytes are immutable, but a parser change can move or resize a section.
    # Preserve embeddings only for identical input at the same offset.
    current = {s["offset"]: (s["heading"], s["body"]) for s in sections}
    cached = {}
    old_rows = conn.execute(
        """SELECT s.id, s.char_offset, s.heading, s.body, g.vec, g.embed_model
           FROM report_sections s LEFT JOIN graph_nodes g
             ON g.node_key = 'sec:' || s.report_id || ':' || s.char_offset
           WHERE s.report_id = ?""", (rep_id,),
    ).fetchall()
    for r in old_rows:
        conn.execute("DELETE FROM sections_fts WHERE rowid = ?", (r["id"],))
        offset = r["char_offset"]
        if current.get(offset) == (r["heading"], r["body"]):
            cached[offset] = (r["embed_model"], r["vec"])
        else:
            key = f"sec:{rep_id}:{offset}"
            conn.execute("DELETE FROM graph_edges WHERE src_key = ? OR dst_key = ?", (key, key))
    conn.execute("DELETE FROM report_sections WHERE report_id = ?", (rep_id,))
    conn.execute("DELETE FROM graph_edges WHERE src_key = ? AND kind = 'has_section'", (rep_id,))
    conn.execute("DELETE FROM graph_nodes WHERE node_key LIKE ?", (f"sec:{rep_id}:%",))

    node_type = "finding" if rep["review_state"] == "reviewed" else "unreviewed_report"
    rep_weight = NODE_WEIGHTS[node_type]

    vecs: list[bytes] | None = None
    embed_model: str | None = None
    if embed:
        to_embed = [f"{title}\n{meta_text}".strip(), *[f"{s['heading']}\n{s['body']}" for s in sections]]
        res = embed_for(conn, to_embed)
        if res is not None:
            embed_model, vecs = res

    rep_vec = vecs[0] if vecs else None
    _upsert_node(
        conn, node_key=rep_id, node_type=node_type, scope=rep["scope_type"],
        project_slug=rep["project_slug"], weight=rep_weight, vec=rep_vec, embed_model=embed_model,
    )
    for idx, sec in enumerate(sections):
        cur = conn.execute(
            """INSERT INTO report_sections(report_id, heading, level, char_offset, body)
               VALUES (?,?,?,?,?)""",
            (rep_id, sec["heading"], sec["level"], sec["offset"], sec["body"]),
        )
        sec_id = cur.lastrowid
        conn.execute(
            "INSERT INTO sections_fts(rowid, heading, body) VALUES (?,?,?)",
            (sec_id, sec["heading"], sec["body"]),
        )
        sec_key = f"sec:{rep_id}:{sec['offset']}"
        if vecs:
            sec_model, sec_vec = embed_model, vecs[idx + 1]
            if sec["offset"] in cached and cached[sec["offset"]] != (sec_model, sec_vec):
                invalidate_vector(conn, sec_key)
        else:
            sec_model, sec_vec = cached.get(sec["offset"], (None, None))
        _upsert_node(
            conn, node_key=sec_key, node_type="section", scope=rep["scope_type"],
            project_slug=rep["project_slug"], weight=NODE_WEIGHTS["section"], vec=sec_vec, embed_model=sec_model,
        )
        conn.execute(
            "INSERT OR REPLACE INTO graph_edges(src_key, dst_key, kind, weight) VALUES (?, ?, 'has_section', 1.0)",
            (rep_id, sec_key),
        )
    if refresh_edges and rep_vec is not None:
        _refresh_similar_edges(conn, node_key=rep_id, scope=rep["scope_type"],
                               project_slug=rep["project_slug"], vec=rep_vec)
    return rep_vec is not None


def backfill_sections(conn: sqlite3.Connection, rep: sqlite3.Row) -> bool:
    """Repair gaps under an embedded report without resending the parent or intact sections."""
    missing = conn.execute(
        """SELECT s.heading, s.body, s.char_offset FROM report_sections s LEFT JOIN graph_nodes g
             ON g.node_key = 'sec:' || s.report_id || ':' || s.char_offset
           WHERE s.report_id=? AND g.vec IS NULL ORDER BY s.char_offset""", (rep["id"],)
    ).fetchall()
    if not missing:
        return True
    result = embed_for(conn, [f"{s['heading']}\n{s['body']}" for s in missing])
    if result is None:
        return False
    model, vectors = result
    for row, vector in zip(missing, vectors, strict=True):
        key = f"sec:{rep['id']}:{row['char_offset']}"
        _upsert_node(conn, node_key=key, node_type="section", scope=rep["scope_type"],
                     project_slug=rep["project_slug"], weight=NODE_WEIGHTS["section"],
                     vec=vector, embed_model=model)
        conn.execute(
            "INSERT OR IGNORE INTO graph_edges(src_key, dst_key, kind, weight) VALUES (?, ?, 'has_section', 1.0)",
            (rep["id"], key),
        )
    return True


def sync_decision_graph(conn: sqlite3.Connection, dec: sqlite3.Row, *, tags: list[str], embed: bool = True,
                      refresh_edges: bool = True) -> bool:
    """Update graph_nodes and structural/semantic edges for one decision."""
    dec_id = dec["id"]
    node_type = "active_decision" if dec["status"] == "active" else "superseded_decision"
    weight = NODE_WEIGHTS[node_type]

    vec: bytes | None = None
    embed_model: str | None = None
    if embed:
        text = f"{dec['choice']}\n{dec['rationale']}\n{' '.join(tags)}".strip()
        res = embed_for(conn, [text])
        if res is not None:
            embed_model, vecs = res
            vec = vecs[0]

    _upsert_node(
        conn, node_key=dec_id, node_type=node_type, scope="project",
        project_slug=dec["project_slug"], weight=weight, vec=vec, embed_model=embed_model,
    )
    conn.execute("DELETE FROM graph_edges WHERE src_key = ? AND kind IN ('cites', 'supersedes')", (dec_id,))
    ev_rows = conn.execute(
        "SELECT report_id FROM decision_evidence WHERE decision_id = ? AND report_id IS NOT NULL",
        (dec_id,),
    ).fetchall()
    for r in ev_rows:
        conn.execute(
            "INSERT OR REPLACE INTO graph_edges(src_key, dst_key, kind, weight) VALUES (?, ?, 'cites', 1.0)",
            (dec_id, r["report_id"]),
        )
    if dec["supersedes_decision_id"]:
        conn.execute(
            "INSERT OR REPLACE INTO graph_edges(src_key, dst_key, kind, weight) VALUES (?, ?, 'supersedes', 1.0)",
            (dec_id, dec["supersedes_decision_id"]),
        )
    if refresh_edges and vec is not None:
        _refresh_similar_edges(conn, node_key=dec_id, scope="project",
                               project_slug=dec["project_slug"], vec=vec)
    return vec is not None


def matching_sections(
    conn: sqlite3.Connection,
    match_query: str,
    report_ids: list[str],
    *,
    per_report: int = 3,
) -> dict[str, list[dict[str, Any]]]:
    """Return top FTS5-matching sections per report_id."""
    if not match_query or not report_ids:
        return {}
    placeholders = ",".join("?" * len(report_ids))
    rows = conn.execute(
        f"""SELECT rs.report_id, rs.heading, rs.char_offset, bm25(sections_fts, 4.0, 1.0) AS score
            FROM sections_fts
            JOIN report_sections rs ON rs.id = sections_fts.rowid
            WHERE sections_fts MATCH ? AND rs.report_id IN ({placeholders})
            ORDER BY score ASC, rs.char_offset ASC""",
        [match_query, *report_ids],
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        bucket = out.setdefault(r["report_id"], [])
        if len(bucket) < per_report and r["heading"]:
            bucket.append({"heading": truncate(r["heading"], 100), "offset": r["char_offset"]})
    return out


def vector_scores(
    conn: sqlite3.Connection,
    query: str,
    *,
    scope: str | None = None,
    project_slug: str | None = None,
    item_filter: tuple[list[str], list[Any]] | None = None,
) -> dict[str, float]:
    """Return {item_key: weighted_cosine} when vectors exist and query embeds; else {}."""
    if not query.strip():
        return {}
    where = ["vec IS NOT NULL"]
    params: list[Any] = []
    if scope == "general":
        where.append("scope = 'personal'")
    elif project_slug:
        where.append("(scope = 'project' AND project_slug = ?)")
        params.append(project_slug)
    if item_filter:
        # Apply the same restrictions as lexical search to a section's parent
        # before loading its vector. The filter SQL comes only from index._filters.
        clauses, values = item_filter
        where.append(f"""(CASE WHEN node_type='section'
            THEN substr(node_key, 5, instr(substr(node_key, 5), ':') - 1) ELSE node_key END)
            IN (SELECT i.item_key FROM search_items i WHERE {" AND ".join(clauses)})""")
        params.extend(values)
    if not conn.execute(f"SELECT 1 FROM graph_nodes WHERE {' AND '.join(where)} LIMIT 1", params).fetchone():
        diagnostics.event("embedding.skipped", reason="no_stored_vectors")
        return {}
    res = embed_for(conn, [query])
    if res is None:
        return {}
    model, [q_vec] = res
    where.append("embed_model = ? AND length(vec) = ?")
    params.extend((model, len(q_vec)))

    rows = conn.execute(
        f"SELECT node_key, node_type, weight, vec FROM graph_nodes WHERE {' AND '.join(where)}",
        params,
    )
    scores: dict[str, float] = {}
    score = _cosine_against(q_vec)
    compatible = False
    for r in rows:
        compatible = True
        sim = score(r["vec"])
        if sim <= 0.0:
            continue
        w_sim = sim * float(r["weight"])
        key = r["node_key"]
        if key.startswith("sec:"):
            # Attribute section vector match back to its parent report_id (taking max).
            rep_id = key.split(":", 2)[1]
            if w_sim > scores.get(rep_id, 0.0):
                scores[rep_id] = w_sim
        elif w_sim > scores.get(key, 0.0):
            scores[key] = w_sim
    if not compatible and hasattr(conn, "embedding_warning") and saved_provider(conn):
        diagnostics.event("embedding.skipped", reason="incompatible_index")
        conn.embedding_warning = (
            "No stored vectors match the query model and dimensions. "
            "Check model settings before rebuilding with library reindex --all --provider."
        )
    return scores


def related_nodes(conn: sqlite3.Connection, node_key: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """Return 1-hop weighted graph neighbors (excluding structural has_section edges)."""
    # Older libraries may contain cross-model similarities. Keep stored edges
    # intact and always show explicit citations and supersession links.
    rows = conn.execute(
        """SELECT dst_key AS key, kind, weight FROM graph_edges e
           WHERE src_key = ? AND kind != 'has_section'
           AND (kind != 'similar_to' OR EXISTS (
               SELECT 1 FROM graph_nodes src JOIN graph_nodes dst ON src.embed_model = dst.embed_model
               WHERE src.node_key = e.src_key AND dst.node_key = e.dst_key
                 AND length(src.vec) = length(dst.vec)
           ))
           UNION ALL
           SELECT src_key AS key, kind, weight FROM graph_edges
           WHERE dst_key = ? AND kind NOT IN ('has_section', 'similar_to')
           ORDER BY weight DESC, key ASC
           LIMIT ?""",
        (node_key, node_key, limit),
    ).fetchall()
    return [{"id": r["key"], "kind": r["kind"], "weight": round(float(r["weight"]), 4)} for r in rows]
