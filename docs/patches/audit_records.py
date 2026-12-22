"""Audit a detached v6 snapshot offline. Print counts only. No Mima service calls."""

import argparse
import hashlib
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path

from mima import index, maintenance, research
from mima.markers import decode


def snapshot(path):
    if not path.is_file() or Path(str(path) + "-wal").exists():
        raise ValueError("Supply a closed SQLite backup without a WAL")
    src = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        src.backup(conn)
    finally:
        src.close()
    conn.row_factory = sqlite3.Row
    if conn.execute("PRAGMA user_version").fetchone()[0] != 6:
        raise ValueError("Expected schema 6")
    return conn


def derived(db):
    # Compare by logical key. Rebuilding sections can change physical row IDs.
    queries = {
        "items": """SELECT item_key, item_type, scope, project_slug, date, i.title, tags_json,
                    trust, f.title, f.body, f.tags, f.concepts
                    FROM search_items i JOIN search_fts f ON i.rowid=f.rowid""",
        "sections": """SELECT report_id, char_offset, level, r.heading, r.body, f.heading, f.body
                       FROM report_sections r JOIN sections_fts f ON r.id=f.rowid""",
        "nodes": "SELECT node_key, node_type, scope, project_slug, weight FROM graph_nodes",
        "links": "SELECT src_key, dst_key, kind FROM graph_edges WHERE kind!='similar_to'",
    }
    return {k: set(map(tuple, db.execute(q))) for k, q in queries.items()}


def audit(db, previous=None):
    os.environ.update(MIMA_NO_EMBED="1", MIMA_NO_LISTEN="1")
    counts = maintenance.validate_library(db)
    db.execute("INSERT INTO sections_fts(sections_fts) VALUES ('integrity-check')")
    errors = Counter()

    def scalar(sql):
        return db.execute(sql).fetchone()[0]

    errors["foreign_keys"] = len(db.execute("PRAGMA foreign_key_check").fetchall())
    errors["request_state"] = scalar("""SELECT count(*) FROM requests q WHERE
        (ingestion_state='ingested') != EXISTS(SELECT 1 FROM reports r WHERE r.request_id=q.id)""")
    errors["request_scope"] = scalar("""SELECT count(*) FROM reports r JOIN requests q ON q.id=r.request_id
        WHERE r.project_slug IS NOT q.project_slug OR r.scope_type != q.scope_type""")
    errors["wrong_project_citations"] = scalar("""SELECT count(*) FROM decision_evidence e
        JOIN decisions d ON e.decision_id=d.id JOIN reports r ON e.report_id=r.id
        WHERE r.project_slug != d.project_slug""")
    counts["unreviewed_citations"] = scalar("""SELECT count(*) FROM decision_evidence e
        JOIN reports r ON e.report_id=r.id WHERE r.review_state!='reviewed'""")
    errors["bad_digest_state"] = scalar("""SELECT count(*) FROM reports
        WHERE (review_state='reviewed') != (digest_json IS NOT NULL
            AND coalesce(json_extract(digest_json,'$.draft'),0)=0)""")
    errors["graph_endpoints"] = scalar("""SELECT count(*) FROM graph_edges e LEFT JOIN graph_nodes a
        ON a.node_key=e.src_key LEFT JOIN graph_nodes b ON b.node_key=e.dst_key
        WHERE a.node_key IS NULL OR b.node_key IS NULL OR a.project_slug != b.project_slug""")
    errors["incompatible_edges"] = scalar("""SELECT count(*) FROM graph_edges e JOIN graph_nodes a
        ON a.node_key=e.src_key JOIN graph_nodes b ON b.node_key=e.dst_key WHERE e.kind='similar_to'
        AND (a.embed_model IS NOT b.embed_model OR a.vec IS NULL OR b.vec IS NULL
             OR length(a.vec) != length(b.vec))""")
    counts["projects"] = scalar("SELECT count(DISTINCT project_slug) FROM search_items")
    counts["citation_links"] = scalar("SELECT count(report_id) FROM decision_evidence")
    counts["decisions_with_reports"] = scalar("SELECT count(DISTINCT decision_id) FROM decision_evidence WHERE report_id IS NOT NULL")
    counts["decisions_with_implementation"] = scalar("SELECT count(DISTINCT decision_id) FROM implementations")
    counts["implementations_with_checks"] = scalar("SELECT count(DISTINCT implementation_id) FROM verifications")
    records = ("requests", "reports", "decisions", "implementations", "verifications")
    if previous is not None:
        reviewed = {r[0] for r in previous.execute("SELECT id FROM reports WHERE review_state='reviewed'")}
        current = {r[0] for r in db.execute("SELECT id FROM reports WHERE review_state='reviewed'")}
        errors["reviews_no_longer_final"] = len(reviewed - current)
        # A change can be legitimate (e.g. a replacement). Report it for inspection.
        counts["changed_existing_rows"] = {}
        for table in (*records, "decision_evidence"):
            current_rows = {r["id"]: dict(r) for r in db.execute(f"SELECT * FROM {table}")}
            original = {r["id"]: dict(r) for r in previous.execute(f"SELECT * FROM {table}")}
            errors["lost_" + table] = len(original.keys() - current_rows.keys())
            counts["changed_existing_rows"][table] = sum(
                original[key] != current_rows[key] for key in original.keys() & current_rows.keys()
            )
    counts["drafts"] = scalar("SELECT count(*) FROM reports WHERE json_extract(digest_json, '$.draft')=1")
    counts["active_citing_drafts"] = scalar("""SELECT count(DISTINCT d.id) FROM decisions d
        JOIN decision_evidence e ON d.id=e.decision_id JOIN reports r ON r.id=e.report_id
        WHERE d.status='active' AND json_extract(r.digest_json, '$.draft')=1""")
    counts["active_without_implementation"] = scalar("""SELECT count(*) FROM decisions d WHERE d.status='active'
        AND NOT EXISTS(SELECT 1 FROM implementations i WHERE i.decision_id=d.id)""")
    counts["section_gaps_with_embedded_parent"] = scalar("""SELECT count(*) FROM graph_nodes a
        JOIN graph_edges e ON a.node_key=e.dst_key JOIN graph_nodes b ON b.node_key=e.src_key
        WHERE e.kind='has_section' AND a.vec IS NULL AND b.vec IS NOT NULL""")
    counts["reviewed"] = scalar("SELECT count(*) FROM reports WHERE review_state='reviewed'")
    counts["awaiting"] = scalar("SELECT count(*) FROM requests WHERE ingestion_state='awaiting_report'")
    counts["vectors_by_type"] = {t: [n, total] for t, n, total in db.execute(
        "SELECT node_type, count(vec), count(*) FROM graph_nodes GROUP BY node_type")}
    for table in records:
        ids = {x[0] for x in db.execute(f"SELECT id FROM {table}")}
        for key in ids:
            result = research.read_any(db, key)
            errors["read_id"] += result["id"] != key
            if table == "decisions":
                end = index.current_decision(db, key)
                errors["replacement_status"] += bool(end) != (result["status"] == "superseded")
                if end:
                    row = db.execute("SELECT status,project_slug FROM decisions WHERE id=?", (end["id"],)).fetchone()
                    errors["replacement_target"] += tuple(row) != ("active", result["project_slug"])
                reports = [r[0] for r in db.execute("""SELECT report_id FROM decision_evidence
                    WHERE decision_id=? AND report_id IS NOT NULL ORDER BY id""", (key,))]
                errors["read_citations"] += result["evidence"]["reports"] != reports
            if table == "reports":
                raw = db.execute("SELECT raw_bytes FROM reports WHERE id=?", (key,)).fetchone()[0]
                errors["sha256"] += hashlib.sha256(raw).hexdigest() != result["sha256"]
                parts = []
                while True:
                    errors["page_trust"] += result["trust"] != "untrusted_evidence"
                    parts.append(result["content"])
                    offset = result["next_offset"]
                    if offset is None:
                        break
                    if offset <= result["offset"]:
                        raise ValueError("Report pagination stalled")
                    result = research.read_any(db, key, offset=offset)
                errors["page_text"] += "".join(parts) != decode(raw)
                counts["pages"] = counts.get("pages", 0) + len(parts)

    before = derived(db)
    counts["graph_nodes"] = len(before["nodes"])
    errors["fts_pairs"] = counts["search_items"] - len(before["items"])
    for table in ("report_sections", "sections_fts"):
        errors[table + "_pairs"] = scalar(f"SELECT count(*) FROM {table}") - len(before["sections"])
    # Regenerate all derived content from canonical rows, independently of previous index membership.
    for table in ("search_fts", "search_items", "sections_fts", "report_sections", "graph_edges", "graph_nodes"):
        db.execute(f"DELETE FROM {table}")
    for row in db.execute("SELECT id FROM requests").fetchall():
        index.index_request(db, row[0])
    maintenance.reindex(db, all_items=True)
    for k, rows in derived(db).items():
        errors[k + "_missing_or_changed"] = len(rows - before[k])
        errors[k + "_unexpected_or_changed"] = len(before[k] - rows)
    return {"counts": counts, "discrepancies": dict(errors)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    result = audit(snapshot(args.snapshot), snapshot(args.previous) if args.previous else None)
    print(json.dumps(result, indent=2))
    raise SystemExit(int(any(result["discrepancies"].values())))
