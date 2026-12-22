"""One search operation for CLI and MCP. The caller owns the connection."""

import sqlite3
from pathlib import Path
from typing import Any

from mima import diagnostics, index, projects, views
from mima.errors import UsageError
from mima.framing import json_evidence_fields


def search(conn: sqlite3.Connection, query: str | None, *,
           project: str | None = None, scope: str | None = None, types: tuple[str, ...] = (),
           tags: tuple[str, ...] = (), include_superseded: bool = True, limit: int = 10,
           choices: bool = False, compact: bool = False, cwd: Path | None = None,
           ask: projects.Asker | None = None) -> dict[str, Any]:
    """Resolve project scope, rank and follow evidence in one read transaction."""
    if project or scope is None or scope == "project":
        # Inside a repo: its project. Outside a repo: everything.
        project = projects.resolve_view(conn, project=project, ask=ask, cwd=cwd)
    if choices:
        if not project or scope not in (None, "project"):
            raise UsageError("--choices requires a linked repo or --project and a single project scope")
        if set(types) - {"decision"}:
            raise UsageError("--choices only supports --type decision")
        types = ("decision",)
    filters = dict(project=project, scope=scope, types=types, tags=tags, limit=limit)
    hints = dict(semantic=[], displaced=[])
    # Keep ranking, supersession and secondary evidence on one SQLite snapshot.
    with conn:
        conn.execute("BEGIN")
        items = index.search(conn, query, include_superseded=include_superseded, **hints, **filters)
        sources = index.source_matches(conn, query, items, **filters)
        decisions = index.decision_matches(conn, query, items, **hints, **filters)
    diagnostics.event("search.evidence", decisions=len(decisions), sources=len(sources))
    if choices:
        return {"query": query, "scope": f"project:{project}", **views.choices(items, decisions),
                **json_evidence_fields()}
    if compact:
        items = views.previews(items)
    result = {"query": query, "count": len(items), "items": items, **json_evidence_fields()}
    if decisions:
        result["decision_matches"] = decisions
    if sources:
        result["source_matches"] = sources
    return result
