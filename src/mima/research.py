"""Research loop services: ask, inbox, read, review."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any

from mima import graph, index
from mima.decisions import test_references
from mima.projects import scope_label
from mima.db import write_tx
from mima.errors import Conflict, NotFound, UsageError, ValidationError
from mima.framing import EVIDENCE_NOTICE, TRUST_UNTRUSTED, json_evidence_fields
from mima.markers import MAX_SUMMARY_CHARS, clean_tags, decode, raw_excerpt
from mima.util import id_prefix, new_request_id, now_iso, require_id, truncate, validate_slug

# Kept short: every word is pasted into a browser AI with every question. The instruction comes
# first, then the marker. The marker is repeated bare at the bottom because copying by selecting
# text most easily leaves the last line behind (seen in a live Claude web test), and the other way
# round, so a partial copy still carries one.
HEADER_INSTRUCTION = "Start your reply by copying the next line exactly (not in a code block):"
HEADER_TEMPLATE = HEADER_INSTRUCTION + "\nMima-Request-Start: {req_id}\n\n"
# Asked for at the end of every answer, so a later agent can see what was researched without
# reading it all. Missing or malformed lines are fine; the review can supply or correct both.
META_INSTRUCTION = "End your reply with these three lines:"
# Long answers cost an agent several page reads; a soft request, since paging copes with any length.
CONCISE_INSTRUCTION = ("Be concise: lead with the answer, skip filler and repetition, keep paragraphs short. "
                       "Aim for under about 3,000 words unless the question truly needs more.")
SUMMARY_LINE = "Mima-Summary: <one sentence stating the conclusion itself, not the topic>"
TAGS_LINE = "Mima-Tags: <3-6 lowercase tags, comma-separated{reuse}>"
EXCERPT_CHARS = 280


def default_question(prompt: str) -> str:
    for line in prompt.splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return s if len(s) <= 120 else s[:119].rstrip() + "…"
    return "Untitled research request"


def prompt_footer(req_id: str, reuse_tags: list[str] | tuple[str, ...] = ()) -> str:
    """Everything after the question: the summary/tags instruction, then the marker again."""
    reuse = f"; reuse where they fit: {', '.join(reuse_tags)}" if reuse_tags else ""
    # The End marker is the third line, so answers end with it as well as start with Start: a copy
    # that misses the top still routes, and one that has Start but no End (nor summary) was cut off.
    return (f"\n\n{CONCISE_INSTRUCTION}\n\n{META_INSTRUCTION}\n{SUMMARY_LINE}\n{TAGS_LINE.format(reuse=reuse)}"
            f"\nMima-Request-End: {req_id}\n")


def paste_ready(prompt_text: str, req_id: str, reuse_tags: list[str] | tuple[str, ...] = ()) -> str:
    return (HEADER_TEMPLATE.format(req_id=req_id) + prompt_text.strip("\n")
            + prompt_footer(req_id, reuse_tags))


def ask(
    conn: sqlite3.Connection,
    *,
    scope_type: str,
    project_slug: str | None,
    prompt_text: str,
    question: str | None,
    actor: str,
) -> dict[str, Any]:
    if not prompt_text or not prompt_text.strip():
        raise ValidationError("prompt text is empty")
    question = (question or "").strip() or default_question(prompt_text)
    created = now_iso()
    reuse_tags = index.scope_tags(conn, scope_type, project_slug)
    researched_before = index.similar_research(conn, question, scope_type=scope_type, project_slug=project_slug)
    with write_tx(conn):
        # BEGIN IMMEDIATE holds the write lock, so nobody can take the id between check and insert.
        for _ in range(20):
            req_id = new_request_id()
            if conn.execute("SELECT 1 FROM requests WHERE id = ?", (req_id,)).fetchone() is None:
                break
        else:  # pragma: no cover - would need ~1e11 requests
            raise ValidationError("could not find an unused request id; try again")
        conn.execute(
            """INSERT INTO requests(id, scope_type, project_slug, question, prompt_text, created_at, created_by)
               VALUES (?,?,?,?,?,?,?)""",
            (req_id, scope_type, project_slug, question, prompt_text, created, actor),
        )
        index.index_request(conn, req_id)
    return {
        "request_id": req_id,
        "scope": scope_label(scope_type, project_slug),
        "project_slug": project_slug,
        "question": question,
        "created_at": created,
        "marker_line": f"Mima-Request-Start: {req_id}",
        "end_marker_line": f"Mima-Request-End: {req_id}",
        "reuse_tags": reuse_tags,
        "researched_before": researched_before,
        "paste_ready_prompt": paste_ready(prompt_text, req_id, reuse_tags),
    }


# --------------------------------------------------------------------------- inbox


_scope_label = scope_label


def inbox(conn: sqlite3.Connection, *, project: str | None, general: bool = False) -> list[dict[str, Any]]:
    """Unreviewed reports: one project's, the general scope's (`general`), or every scope's."""
    if project and general:
        raise UsageError("give --project or --scope general, not both")
    sql = "SELECT * FROM reports WHERE review_state = 'unreviewed'"
    params: list[Any] = []
    if project:
        sql += " AND scope_type = 'project' AND project_slug = ?"
        params.append(validate_slug(project))
    elif general:
        sql += " AND scope_type = 'personal'"
    sql += " ORDER BY imported_at, rowid"
    items = []
    for rep in conn.execute(sql, params).fetchall():
        items.append(
            {
                "id": rep["id"],
                "request_id": rep["request_id"],
                "scope": _scope_label(rep["scope_type"], rep["project_slug"]),
                "title_or_question": index.report_title(conn, rep),
                "provider_label": rep["provider_label"],
                "imported_at": rep["imported_at"],
                "bytes": len(rep["raw_bytes"]),
                "sha256": rep["content_sha256"],
                "preview_kind": "raw_excerpt",
                "excerpt": raw_excerpt(decode(rep["raw_bytes"]), EXCERPT_CHARS),
                **{k: v for k, v in index.report_meta(rep).items() if k in ("summary", "tags")},
                "trust": TRUST_UNTRUSTED,
            }
        )
    return items


# --------------------------------------------------------------------------- read


def get_report(conn: sqlite3.Connection, report_id: str) -> sqlite3.Row:
    report_id = require_id(report_id, "rep", "report")
    rep = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if rep is None:
        raise NotFound(f"report not found: {report_id}")
    return rep


# One page of a report's content. Research answers run to 20-30 pages (60-100k characters), more
# than agents take from one command. With up to ~5k characters of metadata (digest, citing
# decisions) the whole output stays near 15k: under Cursor's reported ~20k cut, which drops the
# head, and Codex's 10k-token cap. Claude Code saves output over ~10-12k to a file it can read
# back, so nothing is lost there.
PAGE_CHARS = 10_000


def page_bounds(content: str, offset: int, limit: int = PAGE_CHARS) -> tuple[int, int | None]:
    """End of the page starting at `offset`, and where the next page starts (None at the end).

    A page ends after a line break when one falls in its second half, so lines are not split.
    """
    if offset < 0:
        raise ValidationError("--offset must be 0 or more")
    if offset > len(content):
        raise ValidationError(f"--offset {offset} is past the end of the report ({len(content)} characters)")
    end = offset + limit
    if end >= len(content):
        return len(content), None
    newline = content.rfind("\n", offset + limit // 2, end)
    if newline != -1:
        end = newline + 1
    return end, end


# The outline on a long report's first page: its headings, each with the offset to read from.
# Real answers have 7-50 headings; 3,000 characters keeps the first page near 18k at worst.
OUTLINE_CHARS = 3_000
OUTLINE_HEADING_CHARS = 100
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*\r?$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def headings(content: str) -> list[tuple[int, str, int]]:
    """Markdown ATX headings as (level, text, offset of the line), skipping fenced code blocks."""
    found, fence, pos = [], None, 0
    for line in content.split("\n"):
        start, pos = pos, pos + len(line) + 1
        m = _FENCE.match(line)
        if m:
            mark = m.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence) and not line.strip().strip(mark[0]):
                fence = None
            continue
        if fence is not None:
            continue
        h = _HEADING.match(line)
        if h and h.group(2).strip():
            found.append((len(h.group(1)), h.group(2).strip(), start))
    return found


def outline(content: str, limit: int = OUTLINE_CHARS) -> list[dict[str, Any]]:
    """Headings with offsets, deepest levels dropped first until the list fits in `limit` characters.

    Falls back to virtual ~2,500-char chunks when a long report has no Markdown headings.
    """
    found = headings(content)
    if not found and content.strip():
        chunks: list[dict[str, Any]] = []
        pos, part = 0, 1
        while pos < len(content):
            end = min(len(content), pos + 2_500)
            if end < len(content):
                nl = content.rfind("\n", pos, end)
                if nl > pos:
                    end = nl + 1
            chunks.append({"heading": f"Part {part}", "offset": pos})
            pos = end
            part += 1
            if len(json.dumps(chunks, ensure_ascii=False)) > limit:
                chunks.pop()
                break
        return chunks
    levels = sorted({level for level, _, _ in found})[:3]

    def entries(depth: int) -> list[dict[str, Any]]:
        keep = set(levels[:depth])
        out = []
        for level, text, start in found:
            if level in keep:
                if len(text) > OUTLINE_HEADING_CHARS:
                    text = text[:OUTLINE_HEADING_CHARS - 1] + "…"
                out.append({"heading": "#" * level + " " + text, "offset": start})
        return out

    def size(items: list[dict[str, Any]]) -> int:
        return len(json.dumps(items, ensure_ascii=False))

    for depth in range(len(levels), 0, -1):
        items = entries(depth)
        if size(items) <= limit:
            return items
    items = entries(1)
    while items and size(items) > limit:
        items.pop()
    return items


def section_slice(content: str, section: str) -> tuple[str, int, int]:
    """Locate a Markdown heading section (exact or case-insensitive substring) and return (heading, start, end)."""
    needle = (section or "").strip().lstrip("#").strip().lower()
    if not needle:
        raise ValidationError("--section must not be empty")
    found = headings(content)
    match_idx = None
    for i, (_, text, _) in enumerate(found):
        if text.lower() == needle:
            match_idx = i
            break
    if match_idx is None:
        for i, (_, text, _) in enumerate(found):
            if needle in text.lower():
                match_idx = i
                break
    if match_idx is None:
        avail = ", ".join(f"{'#' * lvl} {txt}" for lvl, txt, _ in found[:12])
        hint = f" (available: {avail})" if avail else " (report has no Markdown headings)"
        raise NotFound(f"section not found: {section!r}{hint}")
    lvl, txt, start = found[match_idx]
    end = len(content)
    for next_lvl, _, next_start in found[match_idx + 1:]:
        if next_lvl <= lvl:
            end = next_start
            break
    return f"{'#' * lvl} {txt}", start, end


def report_record(conn: sqlite3.Connection, rep: sqlite3.Row, *, raw: bool = False,
                  offset: int = 0, outline_only: bool = False, section: str | None = None) -> dict[str, Any]:
    if raw and (offset or outline_only or section is not None):
        raise UsageError("--raw gives the whole report; leave out --offset, --outline, and --section")
    if outline_only and (offset or section is not None):
        raise UsageError("--outline cannot be combined with --offset or --section")
    if offset and section is not None:
        raise UsageError("pass either --offset or --section, not both")
    req = None
    if rep["request_id"]:
        req = conn.execute("SELECT id, question FROM requests WHERE id = ?", (rep["request_id"],)).fetchone()
    content = decode(rep["raw_bytes"])
    matched_section = None
    if outline_only:
        end, next_offset = offset, None
    elif section is not None:
        matched_section, offset, sec_end = section_slice(content, section)
        page_end, page_next = page_bounds(content, offset)
        end = min(sec_end, page_end)
        next_offset = page_next if page_next is not None and page_next < sec_end else None
    else:
        end, next_offset = (len(content), None) if raw else page_bounds(content, offset)
    out: dict[str, Any] = {
        "kind": "report",
        "id": rep["id"],
        "request_id": rep["request_id"],
        "question": req["question"] if req else None,
        "scope": _scope_label(rep["scope_type"], rep["project_slug"]),
        "source_filename": rep["source_filename"],
        "provider_label": rep["provider_label"],
        "imported_at": rep["imported_at"],
        "imported_by": rep["imported_by"],
        "review_state": rep["review_state"],
        "reviewed_at": rep["reviewed_at"],
        "reviewed_by": rep["reviewed_by"],
        "digest": json.loads(rep["digest_json"]) if rep["digest_json"] else None,
        **index.report_meta(rep),
        "sha256": rep["content_sha256"],
        "bytes": len(rep["raw_bytes"]),
        "trust": TRUST_UNTRUSTED,
        "evidence_notice": EVIDENCE_NOTICE,
        # Before content, so an agent whose output was cut short still sees the totals.
        "content_chars": len(content),
        "offset": offset,
        "next_offset": next_offset,
        "next_command": None if next_offset is None else f"mima read {rep['id']} --offset {next_offset} --json",
    }
    if outline_only or (offset == 0 and next_offset is not None and matched_section is None):
        # A long report's first page (or --outline) lists its sections, so an agent can jump to the one it needs.
        out["outline"] = outline(content)
    if matched_section is not None:
        out["section"] = matched_section
    out["content"] = "" if outline_only else content[offset:end]
    out["cited_by_decisions"] = _decision_summaries(
        conn, " AND d.id IN (SELECT decision_id FROM decision_evidence WHERE report_id = ?)", [rep["id"]])
    rel = graph.related_nodes(conn, rep["id"])
    if rel:
        out["related"] = rel
    if raw:
        out["raw_base64"] = base64.b64encode(rep["raw_bytes"]).decode("ascii")
    return out


def request_record(conn: sqlite3.Connection, req_id: str) -> dict[str, Any]:
    req = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
    if req is None:
        raise NotFound(f"request not found: {req_id}")
    reports = conn.execute(
        "SELECT id, provider_label, review_state, imported_at FROM reports WHERE request_id = ? ORDER BY imported_at, rowid",
        (req_id,),
    ).fetchall()
    out = {
        "kind": "request",
        "id": req["id"],
        "scope": _scope_label(req["scope_type"], req["project_slug"]),
        "question": req["question"],
        "prompt_text": req["prompt_text"],
        "created_at": req["created_at"],
        "created_by": req["created_by"],
        "ingestion_state": req["ingestion_state"],
        "reports": [dict(r) for r in reports],
    }
    if req["ingestion_state"] == "awaiting_report":
        # What to paste into a browser AI: the prompt with its marker lines, so the reply routes itself.
        out["paste_ready_prompt"] = paste_ready(
            req["prompt_text"], req["id"], index.scope_tags(conn, req["scope_type"], req["project_slug"]))
    return out


def _proof_record(proof_json: str | None) -> dict[str, Any] | None:
    if not proof_json:
        return None
    proof = json.loads(proof_json)
    if not isinstance(proof, dict):
        return None
    if proof.get("output_tail"):
        proof.update(json_evidence_fields())
    return proof


def _check(v: sqlite3.Row, *, include_proof: bool = False) -> dict[str, Any]:
    result = {k: v[k] for k in ("id", "status", "notes", "verified_at", "verified_by")}
    if proof := _proof_record(v["proof_json"]):
        result.update(test_references(proof))
        if include_proof:
            result["proof"] = proof
    return result


def decision_record(conn: sqlite3.Connection, dec_id: str) -> dict[str, Any]:
    dec = conn.execute("SELECT * FROM decisions WHERE id = ?", (dec_id,)).fetchone()
    if dec is None:
        raise NotFound(f"decision not found: {dec_id}")

    sup_by = conn.execute("SELECT id FROM decisions WHERE supersedes_decision_id = ?", (dec_id,)).fetchone()
    imps = []
    for imp in conn.execute(
        "SELECT * FROM implementations WHERE decision_id = ? ORDER BY created_at, rowid", (dec_id,)
    ).fetchall():
        vers = conn.execute(
            "SELECT * FROM verifications WHERE implementation_id = ? ORDER BY verified_at, rowid", (imp["id"],)
        ).fetchall()
        imps.append(
            {
                "id": imp["id"],
                "repo": imp["repo"],
                "change_ref": imp["change_ref"],
                **({"verify_cmd": imp["verify_cmd"]} if imp["verify_cmd"] else {}),
                "notes": imp["notes"],
                "created_at": imp["created_at"],
                "created_by": imp["created_by"],
                "verification_status": vers[-1]["status"] if vers else "pending",
                "verifications": [_check(v, include_proof=True) for v in vers],
            }
        )
    out: dict[str, Any] = {
        "kind": "decision",
        "id": dec["id"],
        "project_slug": dec["project_slug"],
        "scope": f"project:{dec['project_slug']}",
        "choice": dec["choice"],
        "rationale": dec["rationale"],
        **({"rules_out": dec["rules_out"]} if dec["rules_out"] else {}),
        "status": dec["status"],
        "supersedes_decision_id": dec["supersedes_decision_id"],
        "superseded_by": sup_by[0] if sup_by else None,
        **({"replaced_by": index.current_decision(conn, dec_id)} if sup_by else {}),
        "created_at": dec["created_at"],
        "created_by": dec["created_by"],
        "evidence": index.decision_evidence(conn, dec_id),
        "implementations": imps,
    }
    # General reports may be cited across projects. Never cross that boundary.
    peers = conn.execute(
        """SELECT d.id, d.choice FROM decision_evidence a
           JOIN decision_evidence b ON b.report_id=a.report_id
           JOIN decisions d ON d.id=b.decision_id
           WHERE a.decision_id=? AND d.id!=a.decision_id AND d.status='active' AND d.project_slug=?
           GROUP BY d.id ORDER BY count(*) DESC, d.created_at DESC, d.id LIMIT 4""",
        (dec_id, dec["project_slug"]),
    ).fetchall()
    if peers:
        out["shared_evidence_decisions"] = [
            {"id": row["id"], "choice": truncate(row["choice"], 180)} for row in peers[:3]
        ]
        if len(peers) > 3:
            out["more_shared_evidence_decisions"] = True
    rel = graph.related_nodes(conn, dec_id)
    if rel:
        out["related"] = rel
    return out


def implementation_record(conn: sqlite3.Connection, imp_id: str) -> dict[str, Any]:
    imp = conn.execute("SELECT * FROM implementations WHERE id = ?", (imp_id,)).fetchone()
    if imp is None:
        raise NotFound(f"implementation not found: {imp_id}")
    vers = conn.execute(
        "SELECT * FROM verifications WHERE implementation_id = ? ORDER BY verified_at, rowid", (imp_id,)
    ).fetchall()
    return {
        "kind": "implementation",
        "id": imp["id"],
        "decision_id": imp["decision_id"],
        "repo": imp["repo"],
        "change_ref": imp["change_ref"],
        "notes": imp["notes"],
        "created_at": imp["created_at"],
        "created_by": imp["created_by"],
        "verification_status": vers[-1]["status"] if vers else "pending",
        "verifications": [_check(v) for v in vers],
    }


def verification_record(conn: sqlite3.Connection, ver_id: str) -> dict[str, Any]:
    v = conn.execute("SELECT * FROM verifications WHERE id = ?", (ver_id,)).fetchone()
    if v is None:
        raise NotFound(f"verification not found: {ver_id}")
    return {"kind": "verification", **dict(v), **test_references(_proof_record(v["proof_json"])),
            **(json_evidence_fields() if v["proof_json"] else {})}


def read_any(conn: sqlite3.Connection, ref: str, *, raw: bool = False, offset: int = 0,
             outline_only: bool = False, section: str | None = None) -> dict[str, Any]:
    """Dispatch on the id prefix."""
    base = (ref or "").strip().lower()
    prefix = id_prefix(base)
    if prefix == "rep":
        return report_record(conn, get_report(conn, base), raw=raw, offset=offset,
                             outline_only=outline_only, section=section)
    if offset or outline_only or section is not None:
        raise ValidationError("--offset, --outline, and --section apply to reports only")
    if prefix == "req":
        return request_record(conn, base)
    if prefix == "dec":
        return decision_record(conn, base)
    if prefix == "imp":
        return implementation_record(conn, base)
    if prefix == "ver":
        return verification_record(conn, base)
    raise ValidationError(
        f"unrecognised id {ref!r}: expected req_, rep_, dec_, imp_ or ver_ followed by a uuid4 (requests: req_<8 letters/digits> too)"
    )


# --------------------------------------------------------------------------- review


def _str_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValidationError(f"{field} must be a list of strings")
    out = []
    for v in value:
        if not isinstance(v, str):
            raise ValidationError(f"{field} must contain only strings")
        if v.strip():
            out.append(v.strip())
    return out


def review(
    conn: sqlite3.Connection,
    report_id: str,
    *,
    findings: list[str],
    uncertainties: list[str],
    citations: list[str],
    provider: str | None,
    actor: str,
    summary: str | None = None,
    tags: list[str] | None = None,
    draft: bool = False,
) -> dict[str, Any]:
    rep = get_report(conn, report_id)
    findings = _str_list(findings, "findings")
    uncertainties = _str_list(uncertainties, "uncertainties")
    citations = list(dict.fromkeys(_str_list(citations, "citations")))
    if not draft and not findings and not uncertainties:
        raise ValidationError("a review needs at least one finding or uncertainty")
    digest: dict[str, Any] = {"findings": findings, "uncertainties": uncertainties, "citations": citations}
    if draft:
        digest["draft"] = True
        digest["draft_by"] = actor
    if summary is not None:
        if not isinstance(summary, str):
            raise ValidationError("summary must be a string")
        if summary.strip():
            if len(summary.strip()) > MAX_SUMMARY_CHARS:
                raise ValidationError(f"summary is longer than {MAX_SUMMARY_CHARS} characters")
            digest["summary"] = summary.strip()
    clean = clean_tags(_str_list(tags, "tags"))
    if clean:
        digest["tags"] = clean
    reviewed_at = None if draft else now_iso()
    new_state = "unreviewed" if draft else "reviewed"
    with write_tx(conn):
        # A courier can retry the same import after another client finishes review.
        # Check under the writer lock so a stale draft cannot demote that review.
        previous = get_report(conn, rep["id"])
        if draft and previous["review_state"] == "reviewed":
            raise Conflict("Draft skipped. This report already has a completed review.",
                           code="already_reviewed")
        if provider is not None and provider.strip():
            conn.execute("UPDATE reports SET provider_label = ? WHERE id = ?", (provider.strip(), rep["id"]))
        conn.execute(
            """UPDATE reports SET review_state = ?, reviewed_at = ?, reviewed_by = ?, digest_json = ?
               WHERE id = ?""",
            (new_state, reviewed_at, None if draft else actor, json.dumps(digest, ensure_ascii=False), rep["id"]),
        )
        updated = get_report(conn, rep["id"])
        if index.report_embedding_body(previous, index.report_meta(previous)) != index.report_embedding_body(
            updated, index.report_meta(updated)
        ):
            graph.invalidate_vector(conn, rep["id"])
        index.index_report(conn, rep["id"])
    return {
        "report_id": rep["id"],
        "review_state": new_state,
        "reviewed_at": reviewed_at,
        "reviewed_by": None if draft else actor,
        "digest": digest,
        "previously_reviewed": rep["review_state"] == "reviewed",
    }


def merge_list_input(data: dict[str, Any], key: str, flags: tuple[str, ...] | list[str]) -> list:
    base = data.get(key)
    if base is None:
        base = []
    elif isinstance(base, str):
        base = [base]
    elif not isinstance(base, list):
        raise ValidationError(f"input field {key!r} must be a list")
    return [*base, *flags]


# --------------------------------------------------------------------------- next action


def _decision_summaries(conn: sqlite3.Connection, where: str, params: list[Any]) -> list[dict[str, Any]]:
    """Short rows (id, choice, status, implementation/verification state) for decisions matching `where`."""
    out = []
    for d in conn.execute(f"SELECT d.* FROM decisions d WHERE 1=1{where} ORDER BY d.created_at, d.rowid",
                          params).fetchall():
        imp = conn.execute("SELECT id FROM implementations WHERE decision_id = ? ORDER BY created_at DESC, rowid DESC",
                           (d["id"],)).fetchone()
        ver = None if imp is None else conn.execute(
            "SELECT status FROM verifications WHERE implementation_id = ? ORDER BY verified_at DESC, rowid DESC",
            (imp["id"],)).fetchone()
        out.append({"id": d["id"], "project_slug": d["project_slug"], "choice": d["choice"],
                    **({"rationale": truncate(d["rationale"], 160)} if d["status"] == "active" and d["rationale"] else {}),
                    "status": d["status"], "created_at": d["created_at"],
                    **({"replaced_by": index.current_decision(conn, d["id"])} if d["status"] != "active" else {}),
                    "implemented": imp is not None,
                    "verification_status": ver["status"] if ver else ("pending" if imp else "not_implemented")})
    return out


STALE_UNREVIEWED_DAYS = 3
STALE_UNVERIFIED_DAYS = 7
STALE_DECISION_DAYS = 90


def _age_days(ts: str | None, now_dt: datetime) -> int | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((now_dt - dt).total_seconds() // 86400))
    except ValueError:
        return None


def _aging_items(
    conn: sqlite3.Connection,
    unreviewed: list[sqlite3.Row],
    unverified: list[sqlite3.Row],
    decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    now_dt = datetime.now(timezone.utc)
    aging: list[dict[str, Any]] = []
    for rep in unreviewed:
        days = _age_days(rep["imported_at"], now_dt)
        if days is not None and days >= STALE_UNREVIEWED_DAYS:
            aging.append({
                "kind": "unreviewed_report",
                "id": rep["id"],
                "age_days": days,
                "title": index.report_title(conn, rep),
                "hint": f"unreviewed for {days} day(s)",
            })
    for imp in unverified:
        days = _age_days(imp["created_at"], now_dt)
        if days is not None and days >= STALE_UNVERIFIED_DAYS:
            aging.append({
                "kind": "unverified_implementation",
                "id": imp["id"],
                "decision_id": imp["decision_id"],
                "age_days": days,
                "title": imp["choice"],
                "hint": f"unverified for {days} day(s)",
            })
    for dec in decisions:
        if dec["status"] != "active":
            continue
        days = _age_days(dec["created_at"], now_dt)
        if days is not None and days >= STALE_DECISION_DAYS:
            aging.append({
                "kind": "active_decision",
                "id": dec["id"],
                "age_days": days,
                "title": dec["choice"],
                "hint": f"active for {days} day(s) (still valid, or superseded?)",
            })
    return aging


def pending_since(
    conn: sqlite3.Connection,
    *,
    since_hours: float = 4.0,
    project: str | None = None,
    general: bool = False,
) -> dict[str, Any]:
    """Session-scoped unresolved items created within the last `since_hours` hours (for Stop hooks)."""
    from datetime import timedelta

    if project and general:
        raise UsageError("give --project or --scope general, not both")
    where, params = "", []
    if project:
        where, params = " AND scope_type = 'project' AND project_slug = ?", [validate_slug(project)]
        scope = f"project:{project}"
    elif general:
        where, scope = " AND scope_type = 'personal'", "general"
    else:
        scope = "all"
    dec_where, dec_params = (" AND d.project_slug = ?", params) if project else ("", [])
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).strftime("%Y-%m-%dT%H:%M:%S")
    except OverflowError:
        raise UsageError("--since extends beyond the supported date range") from None

    items: list[dict[str, Any]] = []
    for rep in conn.execute(
        f"SELECT * FROM reports WHERE review_state = 'unreviewed' AND imported_at >= ?{where} ORDER BY imported_at, rowid",
        [cutoff, *params],
    ).fetchall():
        items.append({"kind": "unreviewed_report", "id": rep["id"], "title": index.report_title(conn, rep),
                      "created_at": rep["imported_at"]})
    if not general:
        for imp in conn.execute(
            f"""SELECT i.*, d.choice FROM implementations i JOIN decisions d ON d.id = i.decision_id
                WHERE d.status = 'active' AND i.created_at >= ?
                AND NOT EXISTS (SELECT 1 FROM verifications v WHERE v.implementation_id = i.id){dec_where}
                ORDER BY i.created_at, i.rowid""",
            [cutoff, *dec_params],
        ).fetchall():
            items.append({"kind": "unverified_implementation", "id": imp["id"], "decision_id": imp["decision_id"],
                          "title": imp["choice"], "created_at": imp["created_at"]})
        for dec in conn.execute(
            f"""SELECT d.* FROM decisions d WHERE d.status = 'active' AND d.created_at >= ?
                AND NOT EXISTS (SELECT 1 FROM implementations i WHERE i.decision_id = d.id){dec_where}
                ORDER BY d.created_at, d.rowid""",
            [cutoff, *dec_params],
        ).fetchall():
            items.append({"kind": "unimplemented_decision", "id": dec["id"], "title": dec["choice"],
                          "created_at": dec["created_at"]})
    return {"scope": scope, "since_hours": since_hours, "count": len(items), "items": items}


def _project_warnings(conn: sqlite3.Connection, project: str) -> dict[str, Any]:
    """Surface gaps even when the affected decisions are absent from a compact view."""
    warnings = {}
    citation = conn.execute("""
        SELECT d.id, r.id, count(*) OVER ()
        FROM decisions d JOIN decision_evidence e ON e.decision_id=d.id
        JOIN reports r ON r.id=e.report_id
        WHERE d.project_slug=? AND d.status='active' AND r.review_state!='reviewed'
        ORDER BY d.created_at, d.id, r.id LIMIT 1
    """, (project,)).fetchone()
    if citation:
        warnings["unreviewed_citations"] = {
            "count": citation[2], "decision_id": citation[0], "report_id": citation[1]
        }
    total, stored, models = conn.execute("""
        SELECT count(*), count(g.vec), count(DISTINCT g.embed_model || ':' || length(g.vec))
        FROM decisions d LEFT JOIN graph_nodes g ON g.node_key=d.id
        WHERE d.project_slug=? AND d.status='active'
    """, (project,)).fetchone()
    provider = graph.saved_provider(conn)
    if (stored < total or models > 1) and provider != "off" and (provider or conn.execute(
        "SELECT 1 FROM graph_nodes WHERE project_slug=? AND vec IS NOT NULL LIMIT 1", (project,)
    ).fetchone()):
        warnings["partial_decision_vectors"] = {"stored": stored, "total": total, "models": models}
    return warnings


def next_action(conn: sqlite3.Connection, *, project: str | None, general: bool = False,
                project_from_repo: bool = False) -> dict[str, Any]:
    """The single most useful next step, with the exact command(s) to run. Read-only.

    Check snapshot freshness first. Otherwise prioritize unreviewed reports, unverified
    implementations, unimplemented active decisions, then requests still waiting for an
    answer. If none are waiting, ask a new question.
    """
    if project and general:
        raise UsageError("give --project or --scope general, not both")
    where, params = "", []
    if project:
        where, params = " AND scope_type = 'project' AND project_slug = ?", [validate_slug(project)]
        scope = f"project:{project}"
    elif general:
        where, scope = " AND scope_type = 'personal'", "general"
    else:
        scope = "all"
    dec_where, dec_params = (" AND d.project_slug = ?", params) if project else ("", [])
    no_decisions = general  # decisions are always project-scoped

    unreviewed = conn.execute(
        f"SELECT * FROM reports WHERE review_state = 'unreviewed'{where} ORDER BY imported_at, rowid", params
    ).fetchall()
    unverified = [] if no_decisions else conn.execute(
        f"""SELECT i.*, d.choice, d.project_slug FROM implementations i JOIN decisions d ON d.id = i.decision_id
            WHERE d.status = 'active'
            AND NOT EXISTS (SELECT 1 FROM verifications v WHERE v.implementation_id = i.id){dec_where}
            ORDER BY i.created_at, i.rowid""", dec_params).fetchall()
    unimplemented = [] if no_decisions else conn.execute(
        f"""SELECT d.* FROM decisions d WHERE d.status = 'active'
            AND NOT EXISTS (SELECT 1 FROM implementations i WHERE i.decision_id = d.id){dec_where}
            ORDER BY d.created_at, d.rowid""", dec_params).fetchall()
    waiting = conn.execute(
        f"SELECT * FROM requests WHERE ingestion_state = 'awaiting_report'{where} ORDER BY created_at DESC, rowid DESC",
        params).fetchall()
    counts = {"unreviewed_reports": len(unreviewed), "unverified_implementations": len(unverified),
              "unimplemented_decisions": len(unimplemented), "awaiting_requests": len(waiting)}

    if getattr(conn, "freshness_warning", None):
        nxt = {"action": "check_freshness", "id": None,
               "why": "Recent changes may be missing. Check a current view of this library first."}
    elif unreviewed:
        rep = unreviewed[0]
        nxt = {"action": "review_report", "id": rep["id"], "title": index.report_title(conn, rep),
               "why": "an imported answer has not been reviewed yet",
               "commands": [f"mima read {rep['id']}",
                            f'mima decision review {rep["id"]} --finding "..." --uncertainty "..." --citation "..."']}
    elif unverified:
        imp = unverified[0]
        nxt = {"action": "verify_implementation", "id": imp["id"], "title": imp["choice"],
               "why": f"{imp['repo']}@{imp['change_ref']} was implemented but never checked",
               "commands": [f'mima decision verify --implementation {imp["id"]} --status pass --notes "..."']}
    elif unimplemented:
        dec = unimplemented[0]
        nxt = {"action": "implement_decision", "id": dec["id"], "title": dec["choice"],
               "why": "a decision was made but nothing records that it was carried out",
               "commands": [f"mima read {dec['id']}",
                            f'mima decision implement --decision {dec["id"]} --repo <repo> --ref <commit> --notes "..."']}
    elif waiting:
        req = waiting[0]
        nxt = {"action": "get_answer", "id": req["id"], "title": req["question"],
               "why": "you asked this but no answer has been imported yet",
               "commands": [f"mima read {req['id']}   # shows the prompt to paste into a browser AI, with its Mima-Request lines",
                            f"mima import --request {req['id']}   # reads the reply from the clipboard after you copy it"]}
    else:
        # Inside a linked repo the project comes for free; otherwise name the target.
        if general:
            target = " --scope general"
        elif project and not project_from_repo:
            target = f" --project {project}"
        else:
            target = ""
        nxt = {"action": "ask", "id": None, "title": "nothing is waiting on you",
               "why": "every report is reviewed and every decision is implemented and verified",
               "commands": [f"mima ask{target} --prompt-file question.md --copy"]}
    decisions = [] if no_decisions else _decision_summaries(conn, dec_where, dec_params)
    aging = _aging_items(conn, unreviewed, unverified, decisions)
    result = {"scope": scope, "counts": counts, "next": nxt, "decisions": decisions, "aging": aging}
    if provider := graph.saved_provider(conn):
        result["embedding_provider"] = provider
    if project and (warnings := _project_warnings(conn, project)):
        result["warnings"] = warnings
    return result
