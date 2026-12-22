"""Report ingestion: the one idempotent path behind `mima import`.

Mima only ever *reads* the files it imports. It never writes, moves,
renames or deletes them, and keeps all of its state in the database.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

from mima import index
from mima.db import write_tx
from mima.errors import Conflict, NotFound, ValidationError
from mima.markers import decode, find_marker, first_line, is_prompt_echo, looks_cut_off, strip_metadata_lines
from mima.util import new_id, now_iso, require_id, validate_slug

MAX_REPORT_BYTES = 20 * 1024 * 1024
PROMPT_ECHO_REASON = "looks like your prompt, not an answer; not imported"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- core ingest


def _find_duplicate(
    conn: sqlite3.Connection, sha: str, request_id: str | None, scope_type: str, project_slug: str | None
) -> str | None:
    if request_id:
        row = conn.execute(
            "SELECT id FROM reports WHERE request_id = ? AND content_sha256 = ?", (request_id, sha)
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT id FROM reports WHERE request_id IS NULL AND scope_type = ?
               AND COALESCE(project_slug, '') = COALESCE(?, '') AND content_sha256 = ?""",
            (scope_type, project_slug, sha),
        ).fetchone()
    return row[0] if row else None


def looks_like_prompt(data: bytes, req: sqlite3.Row) -> bool:
    """Is this text just a copy of the request's own prompt (e.g. the wrong chat bubble was copied)?"""
    from mima.research import paste_ready  # local import: research imports this module's peers

    return is_prompt_echo(decode(data), req["prompt_text"], paste_ready(req["prompt_text"], req["id"]))


def ingest_bytes(
    conn: sqlite3.Connection,
    data: bytes,
    *,
    actor: str,
    request_id: str | None = None,
    scope_type: str | None = None,
    project_slug: str | None = None,
    source_filename: str | None = None,
    provider_label: str | None = None,
) -> dict[str, Any]:
    """Store report bytes exactly once. Idempotent; runs in one BEGIN IMMEDIATE transaction.

    Either ``request_id`` (routed / linked import) or ``scope_type`` (+ ``project_slug``
    for project scope) must be given. Returns a result dict with ``status`` of
    ``imported``, ``duplicate``, ``unknown_request`` or ``prompt_echo``.
    """
    sha = sha256_hex(data)
    try:
        with write_tx(conn):
            if request_id:
                req = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
                if req is None:
                    return {"status": "unknown_request", "request_id": request_id, "report_id": None,
                            "reason": f"no request {request_id} in this library"}
                scope_type, project_slug = req["scope_type"], req["project_slug"]
                if looks_like_prompt(data, req):
                    return {"status": "prompt_echo", "request_id": request_id, "report_id": None,
                            "reason": PROMPT_ECHO_REASON}
            elif scope_type not in ("project", "personal"):
                raise ValidationError("scope_type must be 'project' or 'personal' (shown as general)")
            elif (scope_type == "project") != (project_slug is not None):
                raise ValidationError("project scope requires a project slug (and the general scope forbids one)")

            dup = _find_duplicate(conn, sha, request_id, scope_type, project_slug)
            if dup:
                return {"status": "duplicate", "report_id": dup, "request_id": request_id,
                        "scope_type": scope_type, "project_slug": project_slug, "sha256": sha}

            earlier = [r[0] for r in conn.execute(
                "SELECT id FROM reports WHERE request_id = ? ORDER BY imported_at, rowid", (request_id,))
            ] if request_id else []
            report_id = new_id("rep")
            conn.execute(
                """INSERT INTO reports(id, request_id, scope_type, project_slug, raw_bytes, content_sha256,
                       source_filename, provider_label, imported_at, imported_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (report_id, request_id, scope_type, project_slug, data, sha, source_filename,
                 provider_label, now_iso(), actor),
            )
            if request_id:
                conn.execute("UPDATE requests SET ingestion_state = 'ingested' WHERE id = ?", (request_id,))
                index.index_request(conn, request_id)
            index.index_report(conn, report_id)
            result = {"status": "imported", "report_id": report_id, "request_id": request_id,
                      "scope_type": scope_type, "project_slug": project_slug, "sha256": sha}
            if earlier:
                # A second answer is kept (another AI, or a better copy), but said so: it may be a
                # longer copy of one already stored, and then the shorter one can be ignored.
                result["earlier_reports"] = earlier
            return result
    except sqlite3.IntegrityError:
        # A concurrent writer stored the same bytes first: the unique index makes this a duplicate.
        dup = _find_duplicate(conn, sha, request_id, scope_type or "", project_slug)
        if dup is None:
            raise
        return {"status": "duplicate", "report_id": dup, "request_id": request_id,
                "scope_type": scope_type, "project_slug": project_slug, "sha256": sha}


# --------------------------------------------------------------------------- manual fallback


def marked_request(path: Path | None, data: bytes | None) -> str | None:
    """The request a file or piped answer names in its `Mima-Request` line, if exactly one."""
    if data is None:
        try:
            if path is None or not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
                return None
            data = path.read_bytes()
        except OSError:
            return None
    marker = find_marker(data)
    return marker.request_id if marker.status == "found" else None


def waiting_requests(conn: sqlite3.Connection, *, project_slug: str | None) -> list[str]:
    """Ids of the requests in a project (or general, for None) that have no answer yet."""
    rows = conn.execute(
        "SELECT id FROM requests WHERE ingestion_state = 'awaiting_report' AND project_slug IS ? "
        "ORDER BY created_at DESC, rowid DESC", (project_slug,)).fetchall()
    return [r["id"] for r in rows]


def recent_waiting_requests(conn: sqlite3.Connection, *, max_age_s: int) -> list[str]:
    """Ids of the requests in every project and scope, asked in the last `max_age_s` seconds,
    that have no answer yet."""
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=max_age_s)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rows = conn.execute(
        "SELECT id FROM requests WHERE ingestion_state = 'awaiting_report' AND created_at >= ? "
        "ORDER BY created_at DESC, rowid DESC", (cutoff,)).fetchall()
    return [r["id"] for r in rows]


def plan_manual_import(
    conn: sqlite3.Connection,
    path: Path | None,
    *,
    request_id: str | None,
    project: str | None,
    general: bool,
    latest: bool = False,
    data: bytes | None = None,
    source: str = "file",
) -> dict[str, Any]:
    """Validate a manual import and describe its target (nothing is written).

    Give either ``path`` (a file, never modified) or ``data`` (text piped on stdin).
    ``latest`` targets the most recently asked request.
    """
    from mima.errors import UsageError

    targets = sum(bool(x) for x in (request_id, project, general, latest))
    if targets != 1:
        raise UsageError("give exactly one target: --request <req_id>, --latest, --project <slug> "
                         "or --scope general")
    if data is None:
        if path is None:
            raise UsageError("give a FILE to import, or - to read the answer from stdin")
        try:
            st = os.stat(path)
        except OSError:
            raise NotFound(f"file not found: {path}") from None
        if not stat.S_ISREG(st.st_mode):
            raise ValidationError(f"not a regular file: {path}")
        if st.st_size > MAX_REPORT_BYTES:
            raise ValidationError(f"file too large ({st.st_size} bytes > {MAX_REPORT_BYTES})")
        with path.open("rb") as stream:
            data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValidationError(f"input too large ({len(data)} bytes > {MAX_REPORT_BYTES})")
    if not data.strip():
        raise ValidationError(f"nothing to import: {source} was empty (is the answer on the clipboard?)")
    if latest:
        req = conn.execute("SELECT id FROM requests ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
        if req is None:
            raise NotFound("no requests yet: run `mima ask` first")
        request_id = req["id"]
    marker = find_marker(data)
    if marker.status == "found" and not any(line.strip() for line in strip_metadata_lines(decode(data))):
        raise ValidationError("answer contains only metadata")
    if marker.status == "conflict":
        raise Conflict(
            "file contains conflicting Mima-Request markers; refusing to guess",
            details={"marker_ids": marker.ids},
        )
    plan: dict[str, Any] = {"file": str(path) if path is not None else f"<{source}>", "bytes": len(data),
                            "sha256": sha256_hex(data), "data": data,
                            "first_line": first_line(decode(data)), "has_marker": marker.status == "found",
                            "looks_cut_off": looks_cut_off(marker, decode(data))}
    if request_id:
        request_id = require_id(request_id, "req", "request")
        req = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if req is None:
            raise NotFound(f"request not found: {request_id}")
        if marker.status == "found" and marker.request_id != request_id:
            raise Conflict(
                f"file is marked for {marker.request_id}, not {request_id}; refusing to link it elsewhere",
                details={"marker_id": marker.request_id},
            )
        if looks_like_prompt(data, req):
            raise Conflict(f"this looks like your prompt for {request_id}, not an answer to it; "
                           "copy the AI's reply instead (nothing was imported)")
        plan.update(request_id=request_id, scope_type=req["scope_type"], project_slug=req["project_slug"],
                    question=req["question"])
    else:
        if marker.status == "found":
            raise Conflict(
                f"file carries a marker for {marker.request_id}; import it with --request {marker.request_id}",
                details={"marker_id": marker.request_id},
            )
        if project:
            plan.update(request_id=None, scope_type="project", project_slug=validate_slug(project))
        else:
            plan.update(request_id=None, scope_type="personal", project_slug=None)
    return plan


def describe_target(plan: dict[str, Any]) -> str:
    if plan.get("request_id"):
        where = f"project:{plan['project_slug']}" if plan["project_slug"] else "general"
        return f"request {plan['request_id']} ({where}) — {plan.get('question', '')}"
    if plan["scope_type"] == "project":
        return f"project:{plan['project_slug']} (standalone report)"
    return "general (standalone report)"


def execute_manual_import(conn: sqlite3.Connection, plan: dict[str, Any], *, actor: str, provider: str | None) -> dict[str, Any]:
    return ingest_bytes(
        conn,
        plan["data"],
        actor=actor,
        request_id=plan.get("request_id"),
        scope_type=None if plan.get("request_id") else plan["scope_type"],
        project_slug=None if plan.get("request_id") else plan["project_slug"],
        source_filename=None if plan["file"].startswith("<") else Path(plan["file"]).name,
        provider_label=provider,
    )
