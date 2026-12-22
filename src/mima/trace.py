"""Visualize decision chains (request -> report -> decision -> implementation -> verification)."""

from __future__ import annotations

import sqlite3
from typing import Any

from mima.errors import NotFound
from mima.query import subject
from mima.util import require_id

MAX_LABEL_LEN = 60


def _truncate(text: str, limit: int = MAX_LABEL_LEN) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _mermaid_label(text: str) -> str:
    """Escape text for a double-quoted Mermaid node label."""
    clean = " ".join(text.split())
    return clean.replace('"', "'").replace("<", "&lt;").replace(">", "&gt;")


def _chain_bounds(conn: sqlite3.Connection, dec_id: str) -> list[str]:
    """Return all decision IDs in the supersession chain containing ``dec_id``, oldest first."""
    seen: set[str] = set()
    cur = dec_id
    while cur and cur not in seen:
        seen.add(cur)
        row = conn.execute("SELECT supersedes_decision_id FROM decisions WHERE id = ?", (cur,)).fetchone()
        if row is None:
            raise NotFound(f"decision not found: {cur}")
        if not row["supersedes_decision_id"]:
            break
        cur = row["supersedes_decision_id"]

    root = cur
    chain: list[str] = []
    seen_forward: set[str] = set()
    cur = root
    while cur and cur not in seen_forward:
        seen_forward.add(cur)
        chain.append(cur)
        nxt = conn.execute("SELECT id FROM decisions WHERE supersedes_decision_id = ?", (cur,)).fetchone()
        cur = nxt["id"] if nxt else ""
    return chain


def _decision_node(conn: sqlite3.Connection, dec_id: str) -> dict[str, Any]:
    dec = conn.execute("SELECT * FROM decisions WHERE id = ?", (dec_id,)).fetchone()
    if dec is None:
        raise NotFound(f"decision not found: {dec_id}")

    ev_rows = conn.execute(
        """SELECT r.id, r.request_id, r.review_state, r.provider_label,
                  req.question AS request_question
           FROM decision_evidence de
           JOIN reports r ON r.id = de.report_id
           LEFT JOIN requests req ON req.id = r.request_id
           WHERE de.decision_id = ? AND de.report_id IS NOT NULL
           ORDER BY de.id""",
        (dec_id,),
    ).fetchall()
    evidence = [
        {
            "report_id": r["id"],
            "review_state": r["review_state"],
            "provider_label": r["provider_label"],
            "request_id": r["request_id"],
            "request_question": r["request_question"],
        }
        for r in ev_rows
    ]

    imps = []
    for imp in conn.execute(
        "SELECT * FROM implementations WHERE decision_id = ? ORDER BY created_at, rowid", (dec_id,)
    ).fetchall():
        vers = conn.execute(
            "SELECT id, status, notes, verified_at FROM verifications WHERE implementation_id = ? "
            "ORDER BY verified_at, rowid",
            (imp["id"],),
        ).fetchall()
        imps.append(
            {
                "id": imp["id"],
                "repo": imp["repo"],
                "change_ref": imp["change_ref"],
                "notes": imp["notes"],
                "verification_status": vers[-1]["status"] if vers else "pending",
                "verifications": [dict(v) for v in vers],
            }
        )

    return {
        "id": dec["id"],
        "project_slug": dec["project_slug"],
        "choice": dec["choice"],
        "status": dec["status"],
        "supersedes_decision_id": dec["supersedes_decision_id"],
        "created_at": dec["created_at"],
        "evidence": evidence,
        "implementations": imps,
    }


def build_trace(
    conn: sqlite3.Connection, *, decision_id: str | None = None, project: str | None = None
) -> dict[str, Any]:
    """Build structured decision chains for one decision or a project (or all projects)."""
    if decision_id is not None:
        dec_id = require_id(decision_id, "dec", "decision")
        if conn.execute("SELECT 1 FROM decisions WHERE id = ?", (dec_id,)).fetchone() is None:
            raise NotFound(f"decision not found: {dec_id}")
        dec_ids = _chain_bounds(conn, dec_id)
        nodes = [_decision_node(conn, d) for d in dec_ids]
        proj = nodes[0]["project_slug"]
        title = subject(nodes[-1]["choice"]) or nodes[-1]["choice"]
        chains = [{"project_slug": proj, "subject": title, "decisions": nodes}]
        scope = f"decision:{dec_id}"
    else:
        where = "WHERE project_slug = ?" if project else ""
        params: list[Any] = [project] if project else []
        rows = conn.execute(
            f"SELECT id, supersedes_decision_id FROM decisions {where} ORDER BY created_at, rowid",
            params,
        ).fetchall()
        roots = [r["id"] for r in rows if not r["supersedes_decision_id"]]
        # Fallback if a dangling supersedes reference ever existed
        visited: set[str] = set()
        chains = []
        for root_id in roots:
            if root_id in visited:
                continue
            dec_ids = _chain_bounds(conn, root_id)
            visited.update(dec_ids)
            nodes = [_decision_node(conn, d) for d in dec_ids]
            title = subject(nodes[-1]["choice"]) or nodes[-1]["choice"]
            chains.append({"project_slug": nodes[0]["project_slug"], "subject": title, "decisions": nodes})
        scope = f"project:{project}" if project else "all"

    return {"scope": scope, "chains": chains}


def render_text(trace: dict[str, Any]) -> str:
    """Render decision chains as an ASCII/Unicode workflow tree."""
    chains = trace["chains"]
    if not chains:
        return f"No decisions recorded ({trace['scope']})."

    lines: list[str] = []
    for idx, chain in enumerate(chains):
        if idx > 0:
            lines.append("")
        lines.append(f"Chain: {_truncate(chain['subject'], 70)} (project:{chain['project_slug']})")
        decs = chain["decisions"]
        for d_idx, dec in enumerate(decs):
            has_next = d_idx < len(decs) - 1
            lines.append(f"  {dec['id']} [{dec['status']}]  {dec['choice']}")

            items: list[str] = []
            for ev in dec["evidence"]:
                meta = [ev["review_state"]]
                if ev["provider_label"]:
                    meta.append(ev["provider_label"])
                meta_str = ", ".join(meta)
                if ev["request_id"]:
                    q = _truncate(ev["request_question"] or "", 45)
                    items.append(f"from {ev['request_id']} \"{q}\" -> {ev['report_id']} [{meta_str}]")
                else:
                    items.append(f"from {ev['report_id']} [{meta_str}] (standalone)")

            if dec["implementations"]:
                for imp in dec["implementations"]:
                    vers = imp["verifications"]
                    if vers:
                        ver_str = ", ".join(f"{v['status']}: {v['id']}" for v in vers)
                    else:
                        ver_str = "pending"
                    items.append(f"{imp['id']}  {imp['repo']} @ {imp['change_ref']}  [{ver_str}]")
            else:
                items.append("(no implementation yet)")

            for i, item in enumerate(items):
                branch = "└─" if i == len(items) - 1 else "├─"
                lines.append(f"  {branch} {item}")

            if has_next:
                lines.append("     │")
                lines.append("     ▼ superseded by")

    return "\n".join(lines)


def render_mermaid(trace: dict[str, Any]) -> str:
    """Render decision chains as a Mermaid flowchart LR diagram."""
    lines = ["flowchart LR"]
    chains = trace["chains"]
    if not chains:
        lines.append('  empty["No decisions recorded"]')
        return "\n".join(lines)

    declared: set[str] = set()
    edges: set[tuple[str, str, str | None]] = set()

    def declare(node_id: str, definition: str) -> None:
        if node_id not in declared:
            declared.add(node_id)
            lines.append(f"  {definition}")

    def link(src: str, dst: str, label: str | None = None) -> None:
        key = (src, dst, label)
        if key not in edges:
            edges.add(key)
            if label:
                lines.append(f"  {src} -.->|{label}| {dst}")
            else:
                lines.append(f"  {src} --> {dst}")

    for chain in chains:
        decs = chain["decisions"]
        for d_idx, dec in enumerate(decs):
            dec_id = dec["id"]
            dec_label = _mermaid_label(f"{dec_id} [{dec['status']}]: {_truncate(dec['choice'])}")
            declare(dec_id, f'{dec_id}[["{dec_label}"]]')

            for ev in dec["evidence"]:
                rep_id = ev["report_id"]
                rep_meta = ev["review_state"] + (f", {ev['provider_label']}" if ev["provider_label"] else "")
                rep_label = _mermaid_label(f"{rep_id} ({rep_meta})")
                declare(rep_id, f'{rep_id}["{rep_label}"]')

                if ev["request_id"]:
                    req_id = ev["request_id"]
                    q = _truncate(ev["request_question"] or "", 50)
                    req_label = _mermaid_label(f"{req_id}: {q}")
                    declare(req_id, f'{req_id}(["{req_label}"])')
                    link(req_id, rep_id)

                link(rep_id, dec_id)

            for imp in dec["implementations"]:
                imp_id = imp["id"]
                imp_label = _mermaid_label(f"{imp_id}: {imp['repo']} @ {imp['change_ref']}")
                declare(imp_id, f'{imp_id}["{imp_label}"]')
                link(dec_id, imp_id)

                for ver in imp["verifications"]:
                    ver_id = ver["id"]
                    ver_label = _mermaid_label(f"{ver_id}: {ver['status']}")
                    declare(ver_id, f'{ver_id}(["{ver_label}"])')
                    link(imp_id, ver_id)

            if d_idx > 0:
                prev_id = decs[d_idx - 1]["id"]
                link(prev_id, dec_id, "superseded by")

    return "\n".join(lines)
