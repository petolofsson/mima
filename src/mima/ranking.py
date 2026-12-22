"""Collect candidates, fuse keyword and vector ranks, and retain bounded evidence leads."""

import sqlite3
from typing import Any

from mima import diagnostics, graph
from mima.query import BM25_WEIGHTS, OUTDATED_SQL, TIER, build_match_query

# FTS, browse and vector-only candidates use exactly the same tier expression.
TIER_SQL = (f"CASE WHEN {OUTDATED_SQL} THEN {TIER['superseded_decision']} ELSE CASE i.item_type "
            + " ".join(f"WHEN '{k}' THEN {v}" for k, v in TIER.items()) + " END END")


def keyword_candidates(conn: sqlite3.Connection, query: str, match: str | None,
                       where: list[str], params: list[Any], limit: int) -> list[sqlite3.Row]:
    if match:
        sql = f"""
            SELECT i.*, {TIER_SQL} AS tier, bm25(search_fts, {BM25_WEIGHTS}) AS score,
                   snippet(search_fts, -1, '', '', '…', 32) AS snip, search_fts.body AS body,
                   (search_fts.rowid NOT IN (SELECT rowid FROM search_fts WHERE search_fts MATCH ?)) AS partial
            FROM search_fts JOIN search_items i ON i.rowid = search_fts.rowid
            WHERE search_fts MATCH ? {"AND " + " AND ".join(where) if where else ""}
            ORDER BY partial ASC, tier ASC, score ASC, i.date DESC, i.item_key ASC
            LIMIT ?
        """
        # Items containing every query word rank above items containing only some of them,
        # whatever their tier; within each group the tier order still applies.
        return conn.execute(sql, [build_match_query(query, "AND"), match, *params, limit]).fetchall()
    sql = f"""
        SELECT i.*, {TIER_SQL} AS tier, NULL AS score, NULL AS snip, f.body AS body, 0 AS partial
        FROM search_items i JOIN search_fts f ON f.rowid = i.rowid
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY tier ASC, i.date DESC, i.item_key ASC
        LIMIT ?
    """
    return conn.execute(sql, [*params, limit]).fetchall()


def vector_candidates(conn: sqlite3.Connection, keys: list[str],
                      where: list[str], params: list[Any]) -> list[sqlite3.Row]:
    """Fetch only new candidates, applying the same scope as the lexical query."""
    if not keys:
        return []
    extra_where = [*where, f"i.item_key IN ({','.join('?' * len(keys))})"]
    extra_sql = f"""
        SELECT i.*, {TIER_SQL} AS tier, NULL AS score, NULL AS snip, f.body AS body, 1 AS partial
        FROM search_items i JOIN search_fts f ON f.rowid = i.rowid
        WHERE {" AND ".join(extra_where)}
    """
    return conn.execute(extra_sql, [*params, *keys]).fetchall()


def reciprocal_rank(key: str, fts_rank: dict[str, int], vec_rank: dict[str, int]) -> float:
    r_f = 1.0 / (60 + fts_rank[key]) if key in fts_rank else 0.0
    r_v = 1.0 / (60 + vec_rank[key]) if key in vec_rank else 0.0
    return r_f + r_v


def ordered_candidates(candidates: list[sqlite3.Row], fts_rank: dict[str, int],
                       vec_rank: dict[str, int]) -> list[sqlite3.Row]:
    def order(row):
        return (row["partial"], row["tier"], -reciprocal_rank(row["item_key"], fts_rank, vec_rank),
                float(row["score"]) if row["score"] is not None else 0.0)

    return sorted(candidates, key=order)


def fuse(candidates: list[sqlite3.Row], fts_rank: dict[str, int], vec_rank: dict[str, int],
         limit: int, *, capped: set[str] | None = None) -> list[sqlite3.Row]:
    """Stable sort, then cap lower tiers without disturbing the existing order."""
    ordered = ordered_candidates(candidates, fts_rank, vec_rank)
    if limit < 3:
        return ordered[:limit]
    threshold = TIER["unreviewed_report"]
    cap = max(2, limit // 2)
    if sum(row["tier"] < threshold for row in ordered) < limit // 2:
        return ordered[:limit]
    # Keep the first cap lower-tier candidates, including full matches above partial ones.
    page = []
    remaining = cap
    for row in ordered:
        if row["tier"] >= threshold:
            if not remaining:
                if capped is not None:
                    capped.add(row["item_key"])
                continue
            remaining -= 1
        page.append(row)
        if len(page) == limit:
            break
    return page


def collect_leads(rows: list[sqlite3.Row], fts_rank: dict[str, int], vec_scores: dict[str, float],
                  vec_ordered: list[tuple[str, float]], semantic: list[tuple[str, float]] | None,
                  displaced: list[str] | None) -> None:
    if not rows or not all(row["partial"] for row in rows):
        return
    if displaced is not None:
        # RRF can displace a keyword hit when only some records have vectors.
        visible = {r["item_key"] for r in rows}
        # Bound both shortlists by original rank, even on long pages.
        for key, rank in fts_rank.items():
            if rank > 5:
                break
            if key not in visible and key not in vec_scores and key.startswith("dec_"):
                displaced.append(key)
    if semantic is not None:
        # Reuse the query embedding. A candidate has to outrank at
        # least one returned decision on similarity alone.
        scores = [vec_scores[r["item_key"]] for r in rows
                  if r["item_type"] == "active_decision" and r["item_key"] in vec_scores]
        if scores:
            floor = min(scores)
            semantic.extend((k, score) for k, score in vec_ordered[:5]
                            if k.startswith("dec_") and score > floor)


def _explain(candidates: list[sqlite3.Row], page: list[sqlite3.Row], fts_rank: dict[str, int],
             vec_rank: dict[str, int], vec_scores: dict[str, float], limit: int,
             capped: set[str] | None = None) -> None:
    positions = {row["item_key"]: n for n, row in enumerate(page, 1)}
    diagnostics.event("search.page", keywords=len(fts_rank), vectors=len(vec_rank),
                      candidates=len(candidates), returned=len(page), limit=limit)
    for row in candidates:
        key = row["item_key"]
        status = "selected" if key in positions else "limit"
        if capped and key in capped:
            status = "tier_cap"
        diagnostics.event("search.candidate", id=key, position=positions.get(key), status=status, tier=row["tier"],
                          partial=bool(row["partial"]), bm25=row["score"], keyword_rank=fts_rank.get(key),
                          vector_score=vec_scores.get(key), vector_rank=vec_rank.get(key),
                          rrf=reciprocal_rank(key, fts_rank, vec_rank) if vec_rank else None)


def rank(conn: sqlite3.Connection, query: str, match: str | None, *, scope: str | None,
         project: str | None, where: list[str], params: list[Any], restrict_vectors: bool, limit: int,
         semantic: list[tuple[str, float]] | None, displaced: list[str] | None,
         ) -> tuple[list[sqlite3.Row], dict[str, float]]:
    rows = keyword_candidates(conn, query, match, where, params, limit)
    vec_scores = {}
    if match:
        vec_scores = graph.vector_scores(conn, query, scope=scope, project_slug=project,
                                         item_filter=(where, params) if restrict_vectors else None)
    if not vec_scores:
        if diagnostics.enabled():
            ranks = {r["item_key"]: n for n, r in enumerate(rows, 1)} if match else {}
            _explain(rows, rows, ranks, {}, {}, limit)
        return rows, {}
    fts_rank = {r["item_key"]: idx for idx, r in enumerate(rows, 1)}
    vec_ordered = sorted(vec_scores.items(), key=lambda kv: kv[1], reverse=True)
    vec_rank = {k: idx for idx, (k, _) in enumerate(vec_ordered, 1)}
    extra_keys = [k for k, _ in vec_ordered if k not in fts_rank][:limit]
    candidates = rows + vector_candidates(conn, extra_keys, where, params)
    capped = set() if diagnostics.enabled() else None
    page = fuse(candidates, fts_rank, vec_rank, limit, capped=capped)
    collect_leads(page, fts_rank, vec_scores, vec_ordered, semantic, displaced)
    if capped is not None:
        _explain(candidates, page, fts_rank, vec_rank, vec_scores, limit, capped)
    return page, vec_scores
