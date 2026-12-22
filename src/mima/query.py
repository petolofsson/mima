"""Vocabulary, scope filters and tier definitions shared by ranking and evidence lookup."""

import re
import sqlite3
from typing import Any, Iterable

from mima.errors import UsageError
from mima.markers import clean_tags

TIER = {
    "active_decision": 1,
    "finding": 2,
    "unreviewed_report": 3,
    "request": 3,
    "superseded_decision": 4,
}
TYPE_FILTERS = {
    "decision": ("active_decision", "superseded_decision"),
    "finding": ("finding",),
    "report": ("unreviewed_report", "request"),
}
SCOPES = ("project", "general", "all")
# Column weights for bm25(): title, body, tags, concepts. Tags and concepts are
# weighted strongly so curated vocabulary bridges differently-phrased queries.
BM25_WEIGHTS = "4.0, 1.0, 10.0, 10.0"
SNIPPET_CHARS = 200
STOPWORDS = frozenset(
    """a about an and are as at be by can could do does for from how i if in into is it its
    me my of on or our should so that the this to was we what when where which who why will
    with would you your""".split()
)

# A choice written `<subject>: <what was chosen>`, e.g. `Job queue: Huey with SQLite storage`.
_SUBJECT_RE = re.compile(r"^\s*([^:`\n]{1,60}?)\s*:\s+\S")
SUBJECT_MAX_WORDS = 6


def subject(choice: str) -> str | None:
    """The subject a choice names before its first colon, compared without case; None if it has none."""
    m = _SUBJECT_RE.match(choice)
    if not m or len(m.group(1).split()) > SUBJECT_MAX_WORDS:
        return None
    return " ".join(m.group(1).casefold().split())


def _decision_context(conn: sqlite3.Connection, decision_id: str) -> list[str]:
    """Questions of the cited reports' requests.

    Indexed with the decision so a later agent asking the original question finds it.
    """
    rows = conn.execute(
        """SELECT q.question FROM decision_evidence e JOIN reports r ON r.id = e.report_id
               JOIN requests q ON q.id = r.request_id
           WHERE e.decision_id = ?""",
        (decision_id,),
    ).fetchall()
    return list(dict.fromkeys(r[0] for r in rows if r[0]))


def _content_words(query: str) -> list[str]:
    words = [w for w in re.findall(r"\w+", (query or "").lower()) if w.strip("_")]
    return [w for w in words if w not in STOPWORDS] or words


def query_terms(query: str) -> list[str]:
    return list(dict.fromkeys(_content_words(query)))


def build_match_query(query: str, op: str = "OR") -> str | None:
    terms = query_terms(query)
    if not terms:
        return None
    # Each token is quoted, so FTS5 query syntax inside user text is inert.
    return f" {op} ".join('"' + w.replace('"', "") + '"' for w in terms)


OUTDATED_SQL = """(i.item_type IN ('finding', 'unreviewed_report')
    AND EXISTS (SELECT 1 FROM decision_evidence e WHERE e.report_id = i.item_key)
    AND NOT EXISTS (SELECT 1 FROM decision_evidence e JOIN decisions d ON d.id = e.decision_id
                    WHERE e.report_id = i.item_key AND d.status = 'active'))"""


def _scope_label(row: sqlite3.Row) -> str:
    from mima.projects import scope_label

    return scope_label(row["scope"], row["project_slug"])


def _filters(project: str | None, scope: str | None, types: Iterable[str], tags: Iterable[str],
             include_superseded: bool) -> tuple[list[str], list[Any]]:
    if scope is not None and scope not in SCOPES:
        raise UsageError(f"invalid --scope {scope!r}; choose from {', '.join(SCOPES)}")
    where: list[str] = []
    params: list[Any] = []

    if scope is None:
        if project:
            where.append("(i.scope = 'project' AND i.project_slug = ?)")
            params.append(project)
    elif scope == "project":
        if not project:
            raise UsageError("--scope project requires --project <slug>")
        where.append("(i.scope = 'project' AND i.project_slug = ?)")
        params.append(project)
    elif scope == "general":  # stored as 'personal'
        if project:
            raise UsageError("--scope general cannot be combined with --project")
        where.append("i.scope = 'personal'")
    elif scope == "all":
        if project:
            raise UsageError("--scope all cannot be combined with --project")

    item_types: list[str] = []
    for t in types:
        if t not in TYPE_FILTERS:
            raise UsageError(f"invalid --type {t!r}; choose from {', '.join(TYPE_FILTERS)}")
        item_types.extend(TYPE_FILTERS[t])
    # Only the known types: rows left over from removed features (use-case cards) never show.
    item_types = item_types or list(TIER)
    if not include_superseded:
        item_types = [t for t in item_types if t != "superseded_decision"]
    if item_types:
        where.append(f"i.item_type IN ({','.join('?' * len(item_types))})")
        params.extend(item_types)
    for tag in tags:
        where.append("EXISTS (SELECT 1 FROM json_each(i.tags_json) WHERE value = ?)")
        params.append((clean_tags([tag]) or [tag.strip().lower()])[0])  # "Retinex strength" finds retinex-strength

    return where, params
