"""Maintain search records and hydrate ranked rows with their evidence."""

import json
import secrets
import sqlite3
from contextlib import closing
from typing import Any, Iterable

from mima import graph, ranking
from mima.errors import ValidationError
from mima.framing import TRUST_UNTRUSTED
from mima.markers import answer_meta, clean_tags, decode, first_heading
# Keep the existing import surface for offline replays and callers of index.search.
from mima.matches import decision_matches as decision_matches
from mima.query import (
    BM25_WEIGHTS as BM25_WEIGHTS,
    SCOPES as SCOPES,
    STOPWORDS as STOPWORDS,
    TYPE_FILTERS as TYPE_FILTERS,
    OUTDATED_SQL, SNIPPET_CHARS, TIER,
    _decision_context, _filters, _scope_label, build_match_query, query_terms, subject,
)
from mima.util import truncate


# --------------------------------------------------------------------------- maintenance


def _upsert(
    conn: sqlite3.Connection,
    *,
    key: str,
    item_type: str,
    scope: str,
    project_slug: str | None,
    date: str | None,
    title: str,
    body: str,
    tags: list[str] | None = None,
    concepts: list[str] | None = None,
    trust: str,
) -> None:
    tags = tags or []
    concepts = concepts or []
    row = conn.execute("SELECT rowid FROM search_items WHERE item_key = ?", (key,)).fetchone()
    if row:
        rowid = row[0]
        conn.execute("DELETE FROM search_fts WHERE rowid = ?", (rowid,))
        conn.execute(
            """UPDATE search_items SET item_type=?, scope=?, project_slug=?, date=?, title=?, tags_json=?, trust=?
               WHERE rowid=?""",
            (item_type, scope, project_slug, date, title, json.dumps(tags), trust, rowid),
        )
    else:
        cur = conn.execute(
            """INSERT INTO search_items(item_key, item_type, scope, project_slug, date, title, tags_json, trust)
               VALUES (?,?,?,?,?,?,?,?)""",
            (key, item_type, scope, project_slug, date, title, json.dumps(tags), trust),
        )
        rowid = cur.lastrowid
    conn.execute(
        "INSERT INTO search_fts(rowid, title, body, tags, concepts) VALUES (?,?,?,?,?)",
        (rowid, title, body, " ".join(tags), " ".join(concepts)),
    )


def remove_item(conn: sqlite3.Connection, key: str) -> None:
    row = conn.execute("SELECT rowid FROM search_items WHERE item_key = ?", (key,)).fetchone()
    if row:
        conn.execute("DELETE FROM search_fts WHERE rowid = ?", (row[0],))
        conn.execute("DELETE FROM search_items WHERE rowid = ?", (row[0],))


def index_request(conn: sqlite3.Connection, request_id: str) -> None:
    req = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    if req is None:
        return
    if req["ingestion_state"] != "awaiting_report":
        # Once a report has arrived the report (or its digest) carries the question.
        remove_item(conn, request_id)
        return
    _upsert(
        conn,
        key=req["id"],
        item_type="request",
        scope=req["scope_type"],
        project_slug=req["project_slug"],
        date=req["created_at"],
        title=req["question"],
        body=req["prompt_text"],
        trust="owner_record",
    )


def report_title(conn: sqlite3.Connection, rep: sqlite3.Row) -> str:
    if rep["request_id"]:
        q = conn.execute("SELECT question FROM requests WHERE id = ?", (rep["request_id"],)).fetchone()
        if q:
            return q[0]
    heading = first_heading(decode(rep["raw_bytes"]))
    if heading:
        return truncate(heading, 160)
    return rep["source_filename"] or f"Report {rep['id']}"


def report_meta(rep: sqlite3.Row) -> dict[str, Any]:
    """A report's one-line summary and tags: the review's if it gave them, else the answer's own.

    The answer's own lines are untrusted (an AI describing its own reply); `*_source` says which.
    """
    digest = json.loads(rep["digest_json"]) if rep["digest_json"] else {}
    own = answer_meta(decode(rep["raw_bytes"]))
    summary, summary_source = digest.get("summary"), "review"
    if not summary:
        summary, summary_source = own["summary"], ("answer" if own["summary"] else None)
    tags, tags_source = digest.get("tags") or [], "review"
    if not tags:
        tags, tags_source = own["tags"], ("answer" if own["tags"] else None)
    return {"summary": summary, "summary_source": summary_source, "tags": tags, "tags_source": tags_source}


def report_embedding_body(rep: sqlite3.Row, meta: dict[str, Any]) -> str:
    if rep["review_state"] == "reviewed" and rep["digest_json"]:
        digest = json.loads(rep["digest_json"])
        return "\n".join(
            [*([meta["summary"]] if meta["summary"] else []),
             *digest.get("findings", []), *digest.get("uncertainties", []), *digest.get("citations", [])]
        )
    return meta["summary"] or ""


def index_report(conn: sqlite3.Connection, report_id: str, *, refresh_decisions: bool = True,
                 refresh_edges: bool = True) -> bool:
    """Refresh report indexes and return whether the vector batch succeeded."""
    rep = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if rep is None:
        return False
    title = report_title(conn, rep)
    meta = report_meta(rep)
    graph_meta = report_embedding_body(rep, meta)
    if rep["review_state"] == "reviewed" and rep["digest_json"]:
        _upsert(
            conn,
            key=rep["id"],
            item_type="finding",
            scope=rep["scope_type"],
            project_slug=rep["project_slug"],
            date=rep["reviewed_at"] or rep["imported_at"],
            title=title,
            body=graph_meta,
            tags=meta["tags"],
            trust="reviewed_digest",
        )
    else:
        _upsert(
            conn,
            key=rep["id"],
            item_type="unreviewed_report",
            scope=rep["scope_type"],
            project_slug=rep["project_slug"],
            date=rep["imported_at"],
            title=title,
            body=decode(rep["raw_bytes"]),
            tags=meta["tags"],
            trust=TRUST_UNTRUSTED,
        )
    embedded = graph.sync_report_graph(conn, rep, title=title, meta_text=graph_meta, refresh_edges=refresh_edges)
    if refresh_decisions:
        for (dec_id,) in conn.execute("SELECT decision_id FROM decision_evidence WHERE report_id = ?", (report_id,)):
            index_decision(conn, dec_id)  # they carry this report's tags
    return embedded


def scope_tags(conn: sqlite3.Connection, scope_type: str | None, project_slug: str | None,
               limit: int = 12) -> list[str]:
    """The most used tags in one scope (a project, or general); every scope's with scope_type None."""
    where, params = "", []
    if scope_type is not None:
        where, params = "WHERE i.scope = ? AND i.project_slug IS ?", [scope_type, project_slug]
    rows = conn.execute(
        f"""SELECT j.value AS tag, COUNT(*) AS n FROM search_items i, json_each(i.tags_json) j {where}
            GROUP BY j.value ORDER BY n DESC, j.value LIMIT ?""", [*params, limit]).fetchall()
    return [r["tag"] for r in rows]


def decision_tags(conn: sqlite3.Connection, decision_id: str, choice: str) -> list[str]:
    """The decision's subject, then the tags of the reports it cites, so a tag search finds it too."""
    tags = clean_tags([s]) if (s := subject(choice)) else []  # `Retinex strength: ...` -> retinex-strength
    for rep in conn.execute(
        """SELECT r.* FROM decision_evidence e JOIN reports r ON r.id = e.report_id
           WHERE e.decision_id = ? ORDER BY r.imported_at""",
        (decision_id,),
    ):
        tags.extend(report_meta(rep)["tags"])
    return list(dict.fromkeys(tags))


def index_decision(conn: sqlite3.Connection, decision_id: str, *, sync_graph: bool = True,
                   refresh_edges: bool = True) -> bool:
    """Refresh decision indexes and return whether a new vector was stored."""
    dec = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
    if dec is None:
        return False
    tags = decision_tags(conn, decision_id, dec["choice"])
    old = conn.execute("SELECT tags_json FROM search_items WHERE item_key=?", (decision_id,)).fetchone()
    if old and json.loads(old[0]) != tags:
        graph.invalidate_vector(conn, decision_id)
    body = [dec["rationale"]]
    if dec["rules_out"]:
        body.append(f"Rules out: {dec['rules_out']}")
    body.extend(_decision_context(conn, decision_id))
    _upsert(
        conn,
        key=dec["id"],
        item_type="active_decision" if dec["status"] == "active" else "superseded_decision",
        scope="project",
        project_slug=dec["project_slug"],
        date=dec["created_at"],
        title=dec["choice"],
        body="\n".join(body),
        tags=tags,
        trust="owner_record",
    )
    if sync_graph:
        return graph.sync_decision_graph(conn, dec, tags=tags, refresh_edges=refresh_edges)
    return False


# --------------------------------------------------------------------------- query


def _latest_verification(conn: sqlite3.Connection, imp_id: str) -> tuple[str, dict[str, Any] | None]:
    row = conn.execute(
        "SELECT status, proof_json FROM verifications WHERE implementation_id = ? ORDER BY verified_at DESC, rowid DESC LIMIT 1",
        (imp_id,),
    ).fetchone()
    if not row:
        return "pending", None
    proof = json.loads(row["proof_json"]) if row["proof_json"] else None
    if proof:
        proof = {k: proof[k] for k in ("command", "exit_code", "duration_ms", "git_head", "git_dirty") if k in proof}
    return row["status"], proof


def implementation_summaries(conn: sqlite3.Connection, decision_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM implementations WHERE decision_id = ? ORDER BY created_at, rowid", (decision_id,)
    ).fetchall()
    out = []
    for r in rows:
        status, proof = _latest_verification(conn, r["id"])
        item: dict[str, Any] = {
            "id": r["id"],
            "repo": r["repo"],
            "change_ref": r["change_ref"],
            "verification_status": status,
        }
        if proof:
            item["proof"] = proof
        out.append(item)
    return out


def current_decision(conn: sqlite3.Connection, decision_id: str) -> dict[str, Any] | None:
    """The end of the replacement chain that starts at ``decision_id``: the decision in force now.

    None when ``decision_id`` is itself still active.
    """
    seen, cur = {decision_id}, decision_id
    while True:
        row = conn.execute("SELECT id, choice FROM decisions WHERE supersedes_decision_id = ?", (cur,)).fetchone()
        if row is None or row["id"] in seen:
            break
        seen.add(row["id"])
        cur, choice = row["id"], row["choice"]
    return None if cur == decision_id else {"id": cur, "choice": choice}


# A report whose citing decisions have all been replaced: its findings led to a choice no longer in force.
def replaced_by(conn: sqlite3.Connection, report_id: str) -> list[dict[str, Any]]:
    """The decisions now in force in place of those that cited ``report_id``."""
    rows = conn.execute(
        "SELECT decision_id FROM decision_evidence WHERE report_id = ? ORDER BY id", (report_id,)).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        cur = current_decision(conn, r[0])
        if cur:
            out.setdefault(cur["id"], cur)
    return list(out.values())


def decision_evidence(conn: sqlite3.Connection, key: str) -> dict[str, list[str]]:
    rows = conn.execute(
        """SELECT e.report_id, r.review_state FROM decision_evidence e
           JOIN reports r ON r.id=e.report_id WHERE e.decision_id=? ORDER BY e.id""", (key,)
    ).fetchall()
    result = {"reports": [r[0] for r in rows]}
    drafts = [r[0] for r in rows if r[1] != "reviewed"]
    if drafts:
        result["unreviewed_reports"] = drafts
    return result


def _source_pointers(conn: sqlite3.Connection, item: sqlite3.Row) -> dict[str, Any]:
    key, item_type = item["item_key"], item["item_type"]
    if item_type in ("active_decision", "superseded_decision"):
        dec = conn.execute("SELECT * FROM decisions WHERE id = ?", (key,)).fetchone()
        ev = decision_evidence(conn, key)
        sup_by = conn.execute("SELECT id FROM decisions WHERE supersedes_decision_id = ?", (key,)).fetchone()
        return {
            "status": dec["status"],
            "evidence_reports": ev["reports"],
            **({"unreviewed_reports": ev["unreviewed_reports"]} if "unreviewed_reports" in ev else {}),
            "supersedes": dec["supersedes_decision_id"],
            "superseded_by": sup_by[0] if sup_by else None,
            "implementations": implementation_summaries(conn, key),
        }
    if item_type in ("finding", "unreviewed_report"):
        rep = conn.execute(
            "SELECT id, request_id, provider_label, review_state, reviewed_by FROM reports WHERE id = ?", (key,)
        ).fetchone()
        return {
            "report_id": rep["id"],
            "request_id": rep["request_id"],
            "provider_label": rep["provider_label"],
            "review_state": rep["review_state"],
            "reviewed_by": rep["reviewed_by"],
        }
    req = conn.execute("SELECT id, ingestion_state FROM requests WHERE id = ?", (key,)).fetchone()
    return {"request_id": req["id"], "ingestion_state": req["ingestion_state"]}


def _preamble_hits(conn: sqlite3.Connection, where: list[str], params: list[Any],
                   match: str, marker: str) -> list[tuple[str, int, int]]:
    """Existing v6 sections omit text before the first heading. Search only these
    prefixes with the same tokenizer, without reindexing or writing to the library.
    """
    prefixes = conn.execute(f"""
        SELECT i.item_key, {OUTDATED_SQL} AS outdated, first.char_offset,
               substr(r.raw_bytes, 1, 4 * first.char_offset + 3) AS prefix
        FROM search_items i JOIN reports r ON r.id = i.item_key
        JOIN report_sections first ON first.report_id = i.item_key
        WHERE {" AND ".join(where)} AND first.char_offset > 0
          AND first.char_offset = (SELECT min(char_offset) FROM report_sections WHERE report_id = i.item_key)
    """, params)
    # Offsets count decoded characters. Allow four UTF-8 bytes per character and a BOM.
    with closing(sqlite3.connect(":memory:")) as mem:
        mem.execute("""CREATE VIRTUAL TABLE intro USING fts5(
            id UNINDEXED, outdated UNINDEXED, body, tokenize='porter unicode61')""")
        mem.executemany("INSERT INTO intro VALUES (?, ?, ?)", (
            (r["item_key"], r["outdated"], decode(r["prefix"])[:r["char_offset"]]) for r in prefixes
        ))
        return mem.execute("""SELECT id, outdated, instr(highlight(intro, 2, ?, ''), ?) - 1
                              FROM intro WHERE intro MATCH ? ORDER BY bm25(intro), id""",
                           (marker, marker, match)).fetchall()


def source_matches(
    conn: sqlite3.Connection, query: str | None, items: list[dict[str, Any]], *,
    project: str | None, scope: str | None, types: Iterable[str], tags: Iterable[str], limit: int,
) -> list[dict[str, Any]]:
    """Find reviewed reports omitted from ranked hits, keeping raw text separate."""
    match = build_match_query(query or "", "AND")
    if not match or (types and "finding" not in types):
        return []
    where, params = _filters(project, scope, ("finding",), tags, True)
    marker = secrets.token_hex(16)
    # When all words occur in several reports, prefer a passage that
    # contains them together over a section with scattered mentions.
    terms = query_terms(query or "")
    close = 'NEAR(' + " ".join(f'"{word}"' for word in terms) + ', 24)'
    proximity = """sections_fts.rowid NOT IN
        (SELECT rowid FROM sections_fts WHERE sections_fts MATCH ?),""" if len(terms) > 1 else ""
    rows = conn.execute(f"""
        SELECT i.item_key, {OUTDATED_SQL} AS outdated, s.heading, s.char_offset,
               instr(highlight(sections_fts, 1, ?, ''), ?) - 1 AS pos
        FROM sections_fts JOIN report_sections s ON s.id = sections_fts.rowid
        JOIN search_items i ON i.item_key = s.report_id
        WHERE sections_fts MATCH ? AND {" AND ".join(where)}
        ORDER BY outdated, {proximity} bm25(sections_fts, 4.0, 1.0), i.item_key, s.char_offset
    """, [marker, marker, match, *params, *([close] if proximity else [])])

    # Keep the best section per report. Current preambles precede outdated sections.
    cap = min(limit, 3)
    seen = {item["id"] for item in items}
    candidates = []
    for key, old, heading, offset, pos in rows:
        if key not in seen:
            candidates.append((old, key, heading, offset, pos))
            seen.add(key)
            if len(candidates) == cap:
                break
    if len(candidates) < cap or candidates[-1][0]:
        for key, old, pos in _preamble_hits(conn, where, params, match, marker):
            if key not in seen:
                candidates.append((old, key, None, 0, pos))
        candidates.sort(key=lambda c: c[0])

    out = []
    for old, key, heading, offset, pos in candidates[:cap]:
        rep = conn.execute("SELECT scope_type AS scope, project_slug, raw_bytes FROM reports WHERE id=?",
                           (key,)).fetchone()
        if heading is not None:
            # Section bodies are stripped at import. Restore leading whitespace
            # before converting the highlighted position to a report offset.
            section = decode(rep["raw_bytes"])[offset:]
            pos += len(section) - len(section.lstrip())
        # Preserve nearby qualifiers such as "do not use" before the first hit.
        offset += max(0, pos - 200)
        hit = {"report_id": key, "scope": _scope_label(rep), "heading": truncate(heading or "", 100),
               "offset": offset, "trust": TRUST_UNTRUSTED}
        if old:
            hit.update(label="outdated", replaced_by=replaced_by(conn, key))
        out.append(hit)
    return out


def search(
    conn: sqlite3.Connection,
    query: str | None,
    *,
    project: str | None = None,
    scope: str | None = None,
    types: Iterable[str] = (),
    tags: Iterable[str] = (),
    include_superseded: bool = True,
    limit: int = 10,
    semantic: list[tuple[str, float]] | None = None,
    displaced: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not 1 <= limit <= 500:
        raise ValidationError("--limit must be between 1 and 500")

    where, params = _filters(project, scope, types, tags, include_superseded)

    match = build_match_query(query or "")
    rows, vec_scores = ranking.rank(
        conn, query or "", match, project=project, scope=scope, where=where, params=params,
        restrict_vectors=bool(types or tags or not include_superseded), limit=limit,
        semantic=semantic, displaced=displaced,
    )
    return _hydrate(conn, rows, match, vec_scores)


def _hydrate(conn: sqlite3.Connection, rows: list[sqlite3.Row], match: str | None,
             vec_scores: dict[str, float]) -> list[dict[str, Any]]:
    report_ids = [r["item_key"] for r in rows if r["item_type"] in ("finding", "unreviewed_report")]
    sec_hits = graph.matching_sections(conn, match, report_ids) if match and report_ids else {}

    results = []
    for r in rows:
        snippet = r["snip"] or ""
        if not snippet.strip() or snippet.strip() == "…":
            snippet = r["body"] or ""
        item: dict[str, Any] = {
            "id": r["item_key"],
            "item_type": r["item_type"],
            "scope": _scope_label(r),
            "date": r["date"],
            "title_or_question": r["title"],
            "snippet": truncate(snippet, SNIPPET_CHARS),
            "source_pointers": _source_pointers(conn, r),
            "trust": r["trust"],
        }
        if r["item_type"] == "superseded_decision":
            item["label"] = "superseded"
            item["replaced_by"] = current_decision(conn, r["item_key"])
        elif r["tier"] == TIER["superseded_decision"]:
            item["label"] = "outdated"
            item["replaced_by"] = replaced_by(conn, r["item_key"])
        if r["item_type"] in ("active_decision", "superseded_decision"):
            dec = conn.execute("SELECT choice, rationale FROM decisions WHERE id = ?", (r["item_key"],)).fetchone()
            item["choice"] = dec["choice"]
            item["rationale"] = truncate(dec["rationale"], 1000)
        tags = json.loads(r["tags_json"])
        if tags:
            item["tags"] = tags
        if r["item_type"] in ("finding", "unreviewed_report"):
            rep = conn.execute("SELECT raw_bytes, digest_json FROM reports WHERE id = ?", (r["item_key"],)).fetchone()
            if rep is not None:
                meta = report_meta(rep)
                if meta["summary"]:
                    item["summary"] = meta["summary"]
                    item["summary_source"] = meta["summary_source"]
            if r["item_key"] in sec_hits:
                item["matching_sections"] = sec_hits[r["item_key"]]
        if r["score"] is not None:
            item["score"] = round(float(r["score"]), 4)
            item["matched"] = "some words" if r["partial"] else "all words"
        elif r["item_key"] in vec_scores:
            item["vector_score"] = round(vec_scores[r["item_key"]], 4)
            item["matched"] = "semantic"
        results.append(item)
    return results


def _stems(text: str) -> set[str]:
    return {w[:5] for w in query_terms(text)}


def similar_research(conn: sqlite3.Connection, question: str, *, scope_type: str,
                     project_slug: str | None, limit: int = 3) -> list[dict[str, Any]]:
    """Earlier research in the same scope that covers most of the question's words.

    Shown by `mima ask` before a new request is saved, so the same thing is not researched twice.
    """
    q = _stems(question)
    if not q:
        return []
    if scope_type == "project":
        hits = search(conn, question, project=project_slug, scope="project", include_superseded=False, limit=30)
    else:
        hits = search(conn, question, scope="general", include_superseded=False, limit=30)
    out = []
    for h in hits:
        seen = _stems(" ".join([h["title_or_question"], h.get("summary") or "", h.get("choice") or "",
                                " ".join(h.get("tags") or [])]))
        common = len(q & seen)
        if common / len(q) >= 0.6 and common >= min(2, len(q)):
            out.append({"id": h["id"], "item_type": h["item_type"], "date": h["date"],
                        "title_or_question": h["title_or_question"], "summary": h.get("summary"),
                        "trust": h["trust"]})
        if len(out) == limit:
            break
    return out
