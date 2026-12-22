"""Project decisions with pinned evidence, implementations and verifications."""

from __future__ import annotations

import re
import shlex
import sqlite3
from typing import Any

from mima import graph, index
from mima.db import write_tx
from mima.errors import Conflict, NotFound
from mima.query import subject
from mima.util import new_id, now_iso, optional_text, require_id, require_text, validate_slug

VERIFY_STATUSES = ("pass", "fail", "partial")
REPLACES_NONE = "none"  # "supersedes": "none" says the new decision replaces no active one
SIMILAR_LIMIT = 5
SIMILAR_SHARE = 0.5
SEMANTIC_SIMILAR_THRESHOLD = 0.85


def _words(text: str) -> set[str]:
    """Word stems of a choice, numbers left out: two values for one setting should match."""
    return {w for w in index._stems(text) if not w.replace("_", "").isdigit()}


def similar_active(conn: sqlite3.Connection, project: str, choice: str) -> list[dict[str, Any]]:
    """Active decisions of the project that ``choice`` may replace.

    Those with the same subject come first. Then those whose choice shares at least two words, and
    at least half the words of the shorter of the two, or high vector similarity (>= 0.85).
    """
    new, new_subject = _words(choice), subject(choice)
    q_vec: bytes | None = None
    vec_by_dec: dict[str, bytes] = {}
    has_vecs = conn.execute(
        "SELECT node_key, vec, embed_model FROM graph_nodes "
        "WHERE project_slug = ? AND node_type = 'active_decision' AND vec IS NOT NULL",
        (project,),
    ).fetchall()
    if has_vecs:
        res = graph.embed_for(conn, [choice])
        if res is not None:
            model, [q_vec] = res
            vec_by_dec = {r["node_key"]: r["vec"] for r in has_vecs if r["embed_model"] == model}

    hits = []
    for d in conn.execute("SELECT id, choice, created_at FROM decisions WHERE project_slug = ? AND status = 'active'",
                          (project,)).fetchall():
        old = _words(d["choice"])
        common = len(new & old)
        shorter = max(1, min(len(new), len(old)))
        same_subject = new_subject is not None and subject(d["choice"]) == new_subject
        cos = graph.cosine(q_vec, vec_by_dec[d["id"]]) if q_vec is not None and d["id"] in vec_by_dec else 0.0
        if same_subject or (common >= 2 and common >= SIMILAR_SHARE * shorter) or cos >= SEMANTIC_SIMILAR_THRESHOLD:
            rank = 2.0 if same_subject else max(common / shorter, cos)
            hits.append((rank, d["created_at"], {"id": d["id"], "choice": d["choice"],
                                                 "same_subject": same_subject, "created_at": d["created_at"]}))
    hits.sort(key=lambda h: (-h[0], h[1]))
    return [h[2] for h in hits[:SIMILAR_LIMIT]]


def decide(
    conn: sqlite3.Connection,
    *,
    project: str,
    choice: Any,
    rationale: Any,
    reports: list[str],
    supersedes: str | None,
    actor: str,
    rules_out: str | None = None,
) -> dict[str, Any]:
    project = validate_slug(project)
    choice = require_text(choice, "choice")
    rationale = require_text(rationale, "rationale")
    rules_out = optional_text(rules_out, "rules_out")
    report_ids = list(dict.fromkeys(require_id(r, "rep", "report") for r in reports))
    replaces_none = isinstance(supersedes, str) and supersedes.strip().lower() == REPLACES_NONE
    if replaces_none:
        supersedes = None
    elif supersedes:
        supersedes = require_id(supersedes, "dec", "decision")

    dec_id = new_id("dec")
    created = now_iso()
    with write_tx(conn):
        for rid in report_ids:
            rep = conn.execute("SELECT scope_type, project_slug FROM reports WHERE id = ?", (rid,)).fetchone()
            if rep is None:
                raise NotFound(f"report not found: {rid}")
            if rep["scope_type"] == "project" and rep["project_slug"] != project:
                raise Conflict(
                    f"report {rid} belongs to another project; a decision may cite only its own project's "
                    "or general reports",
                    details={"report_id": rid},
                )
        if supersedes:
            old = conn.execute("SELECT * FROM decisions WHERE id = ?", (supersedes,)).fetchone()
            if old is None:
                raise NotFound(f"decision not found: {supersedes}")
            if old["project_slug"] != project:
                raise Conflict(f"decision {supersedes} belongs to another project")
            if old["status"] != "active":
                raise Conflict(f"decision {supersedes} is already superseded")
        elif not replaces_none:
            # Decisions cannot be changed once recorded, so ask now, before two can both be in force.
            similar = similar_active(conn, project, choice)
            if similar:
                raise Conflict(
                    "similar decisions are still active: if the new one replaces one of them, rerun with "
                    '"supersedes": "<dec_id>" (or --supersedes <dec_id>); if it replaces none, with '
                    '"supersedes": "none"',
                    details={"similar_active_decisions": similar},
                    code="possible_replacement",
                )
        conn.execute(
            """INSERT INTO decisions(id, project_slug, choice, rationale, rules_out, status, supersedes_decision_id,
                   created_at, created_by) VALUES (?,?,?,?,?, 'active', ?,?,?)""",
            (dec_id, project, choice, rationale, rules_out, supersedes, created, actor),
        )
        for rid in report_ids:
            conn.execute("INSERT INTO decision_evidence(decision_id, report_id) VALUES (?,?)", (dec_id, rid))
        if supersedes:
            conn.execute("UPDATE decisions SET status = 'superseded' WHERE id = ?", (supersedes,))
            index.index_decision(conn, supersedes)
        index.index_decision(conn, dec_id)
    return {
        "decision_id": dec_id,
        "project_slug": project,
        "status": "active",
        "choice": choice,
        "rationale": rationale,
        **({"rules_out": rules_out} if rules_out else {}),
        "evidence": index.decision_evidence(conn, dec_id),
        "supersedes_decision_id": supersedes,
        "created_at": created,
        "created_by": actor,
    }


def implement(
    conn: sqlite3.Connection, *, decision: str, repo: str, ref: str, notes: str | None, actor: str,
    verify_cmd: str | None = None,
) -> dict[str, Any]:
    decision = require_id(decision, "dec", "decision")
    repo = require_text(repo, "repo")
    ref = require_text(ref, "ref")
    notes = optional_text(notes, "notes")
    verify_cmd = optional_text(verify_cmd, "verify_cmd")
    imp_id = new_id("imp")
    created = now_iso()
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM decisions WHERE id = ?", (decision,)).fetchone() is None:
            raise NotFound(f"decision not found: {decision}")
        conn.execute(
            """INSERT INTO implementations(id, decision_id, repo, change_ref, verify_cmd, notes, created_at, created_by)
               VALUES (?,?,?,?,?,?,?,?)""",
            (imp_id, decision, repo, ref, verify_cmd, notes, created, actor),
        )
    return {
        "implementation_id": imp_id,
        "decision_id": decision,
        "repo": repo,
        "change_ref": ref,
        **({"verify_cmd": verify_cmd} if verify_cmd else {}),
        "notes": notes,
        "verification_status": "pending",
        "created_at": created,
        "created_by": actor,
    }


def test_references(proof: dict[str, Any] | None) -> dict[str, Any]:
    """Literal test targets requested by one command, never an assertion that they ran."""
    cmd = proof.get("command") if isinstance(proof, dict) else None
    # Accept only simple invocations. Never interpret shell scripts, output or prose.
    if not isinstance(cmd, str) or re.search(r"[;&|<>#$\x60\\*?{}\r\n]", cmd):
        return {}
    try:
        args = shlex.split(cmd)
    except ValueError:
        return {}
    if args[:2] == ["uv", "run"]:
        args = args[2:]
    if not args:
        return {}
    if re.fullmatch(r"(?:.*/)?python(?:3(?:\.\d+)?)?", args[0]):
        args = args[1:]
        if args[:1] == ["-B"]:
            args = args[1:]
        if len(args) < 2 or args[0] != "-m" or args[1] not in ("pytest", "unittest"):
            return {}
        args = args[1:]
    elif not re.fullmatch(r"(?:.*/)?pytest", args[0]):
        return {}
    if args[0] == "unittest":
        target = r"(?:\w+\.){2,}test_\w+"
    else:
        target = r"[\w./ -]+\.py::(?:\w+::)*test\w*(?:\[[\w. /+-]+\])?"

    refs = {}
    for arg in args[1:]:
        if re.fullmatch(r"-[qvx]+|--quiet|--verbose|--disable-warnings|--", arg):
            continue
        # An unknown option may consume the next word. An unquoted '[' can glob.
        if arg.startswith("-") or ("[" in arg and f"'{arg}'" not in cmd and f'"{arg}"' not in cmd):
            return {}
        if len(arg) <= 256 and re.fullmatch(target, arg):
            refs[arg] = None
    if not refs:
        return {}
    return {"test_refs": list(refs)[:5], **({"more_test_refs": len(refs) - 5} if len(refs) > 5 else {})}


def verify(
    conn: sqlite3.Connection, *, implementation: str, status: str, notes: str | None, actor: str,
    proof: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import json

    implementation = require_id(implementation, "imp", "implementation")
    if status not in VERIFY_STATUSES:
        from mima.errors import UsageError

        raise UsageError(f"--status must be one of {', '.join(VERIFY_STATUSES)}")
    notes = optional_text(notes, "notes")
    proof_json = json.dumps(proof, ensure_ascii=False) if proof is not None else None
    ver_id = new_id("ver")
    verified = now_iso()
    with write_tx(conn):
        imp = conn.execute("SELECT decision_id FROM implementations WHERE id = ?", (implementation,)).fetchone()
        if imp is None:
            raise NotFound(f"implementation not found: {implementation}")
        conn.execute(
            """INSERT INTO verifications(id, implementation_id, status, notes, proof_json, verified_at, verified_by)
               VALUES (?,?,?,?,?,?,?)""",
            (ver_id, implementation, status, notes, proof_json, verified, actor),
        )
    return {
        "verification_id": ver_id,
        "implementation_id": implementation,
        "decision_id": imp["decision_id"],
        "status": status,
        "notes": notes,
        **({"proof": proof} if proof is not None else {}),
        **test_references(proof),
        "verified_at": verified,
        "verified_by": actor,
    }
