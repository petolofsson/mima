"""Which project a command is about: from --project, --scope, or the git repo it runs in.

The repo -> project link is kept in the database (table repo_links), never in a file inside the
repo, so nothing gets committed by accident. A repo is matched on its top folder first, then on
its `origin` remote address, so a moved or re-cloned repo still finds its project.

Research that belongs to no project lives in the `general` scope. It is stored as
scope_type 'personal' (its name before 2026-12): the stored reports are immutable, so the old
value stays in the database and only the name shown and accepted changes.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from mima.db import write_tx
from mima.errors import ConfirmationRequired, NotFound, UsageError
from mima.util import SLUG_RE, now_iso, validate_slug

GENERAL = "general"
STORED_GENERAL = "personal"  # value in scope_type / search_items.scope


def is_general(scope: str | None) -> bool:
    return scope == GENERAL


def scope_label(scope_type: str, slug: str | None) -> str:
    """What users see: `project:<slug>` or `general`."""
    if scope_type == "project":
        return f"project:{slug}"
    if scope_type == STORED_GENERAL:
        return GENERAL
    return scope_type


# --------------------------------------------------------------------------- git


@dataclass(frozen=True)
class Repo:
    root: str
    remote: str | None

    @property
    def suggested_slug(self) -> str:
        return slug_from_name(Path(self.root).name)


def _git_dir(top: Path) -> Path | None:
    """The git directory for a work tree top: `.git` itself, or where a `.git` file points
    (worktrees and submodules write `gitdir: <path>` there)."""
    dot = top / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        try:
            line = dot.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if line.startswith("gitdir:"):
            target = Path(line[len("gitdir:"):].strip())
            return (top / target).resolve() if not target.is_absolute() else target
    return None


def _origin_url(git_dir: Path) -> str | None:
    """`[remote "origin"] url` from the repo's config; a linked worktree's config is in its commondir."""
    common = git_dir
    commondir = git_dir / "commondir"
    if commondir.is_file():
        try:
            common = (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        except OSError:
            pass
    try:
        lines = (common / "config").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_origin = False
    for raw in lines:
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            in_origin = re.fullmatch(r'\[\s*remote\s+"origin"\s*\]', line) is not None
            continue
        if in_origin:
            key, sep, value = line.partition("=")
            if sep and key.strip().lower() == "url":
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                return value or None
    return None


def normalise_remote(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    if "://" in url:
        # Keep host and repository path, never credentials, signed queries or fragments.
        scheme, rest = url.split("://", 1)
        authority, slash, path = re.split("[?#]", rest, maxsplit=1)[0].partition("/")
        url = scheme + "://" + authority.rsplit("@", 1)[-1] + slash + path
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    return url or None


def detect_repo(cwd: Path | None = None) -> Repo | None:
    """The git repo containing `cwd` (default: the current directory), or None.

    Read straight from the `.git` folder, so the git program does not need to be installed.
    """
    try:
        start = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
    except OSError:
        return None
    ceilings = {Path(c).resolve() for c in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if c}
    for top in (start, *start.parents):
        if top in ceilings:
            break  # like git: never look in or above a ceiling folder
        git_dir = _git_dir(top)
        if git_dir is not None:
            return Repo(root=str(top), remote=normalise_remote(_origin_url(git_dir)))
    return None


def slug_from_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:64].strip("-_")
    return slug if slug and SLUG_RE.match(slug) else "project"


# --------------------------------------------------------------------------- links


def linked_project(conn: sqlite3.Connection, repo: Repo) -> str | None:
    row = conn.execute("SELECT project_slug FROM repo_links WHERE repo_root = ?", (repo.root,)).fetchone()
    if row is not None:
        return row["project_slug"]
    if repo.remote and not conn.execute("SELECT 1 FROM meta WHERE key=?", ("unlinked:" + repo.root,)).fetchone():
        # Old libraries can contain unsanitised URLs. Never guess between projects.
        matches = {slug for remote, slug in conn.execute(
            "SELECT remote_url, project_slug FROM repo_links WHERE remote_url IS NOT NULL"
        ) if normalise_remote(remote) == normalise_remote(repo.remote)}
        if len(matches) == 1:
            slug = matches.pop()
            if not getattr(conn, "read_only", False):
                link(conn, repo, slug)
            return slug
    return None


def link(conn: sqlite3.Connection, repo: Repo, slug: str) -> dict:
    slug = validate_slug(slug)
    repo = Repo(repo.root, normalise_remote(repo.remote))
    with write_tx(conn):
        conn.execute("DELETE FROM meta WHERE key=?", ("unlinked:" + repo.root,))
        conn.execute(
            """INSERT INTO repo_links(repo_root, remote_url, project_slug, created_at) VALUES (?,?,?,?)
               ON CONFLICT(repo_root) DO UPDATE SET remote_url = excluded.remote_url,
                                                    project_slug = excluded.project_slug""",
            (repo.root, repo.remote, slug, now_iso()),
        )
    return {"repo_root": repo.root, "remote_url": repo.remote, "project_slug": slug}


def unlink(conn: sqlite3.Connection, repo: Repo) -> int:
    with write_tx(conn):
        n = conn.execute("DELETE FROM repo_links WHERE repo_root = ?", (repo.root,)).rowcount
        if n and repo.remote:
            # Prevent automatic relinking without erasing any other checkout's choice.
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?, '1')", ("unlinked:" + repo.root,))
    return n


def project_exists(conn: sqlite3.Connection, slug: str) -> bool:
    from mima.db import known_project_slugs

    return slug in known_project_slugs(conn)


def not_linked_error(repo: Repo) -> NotFound:
    return NotFound(
        f"this repo ({repo.root}) has no Mima project yet. Ask the owner, then start one with "
        f"`mima setup project link {repo.suggested_slug}` (or pass --project <slug>)",
        code="repo_not_linked",
        details={"repo_root": repo.root, "suggested_project": repo.suggested_slug},
    )


# --------------------------------------------------------------------------- resolution

# Asks a yes/no question on the terminal; None when nobody can answer (an agent, a pipe, --json).
Asker = Callable[[str], bool]


def repo_project(conn: sqlite3.Connection, *, ask: Asker | None, cwd: Path | None = None) -> str | None:
    """The project for the repo we are in; None outside a repo.

    An unlinked repo prompts when `ask` is given, and otherwise fails with a message saying how to
    link it (never waits for input).
    """
    repo = detect_repo(cwd)
    if repo is None:
        return None
    slug = linked_project(conn, repo)
    if slug is not None:
        return slug
    if ask is None:
        raise not_linked_error(repo)
    name = repo.suggested_slug
    if project_exists(conn, name):
        question = f"No Mima project is linked to this repo ({repo.root}). Use the existing project `{name}`?"
    else:
        question = f"No Mima project for this repo ({repo.root}). Start one called `{name}`?"
    if not ask(question):
        raise ConfirmationRequired(
            "repo not linked; nothing was done. Link it with `mima setup project link <name>`, or pass --project <slug>",
            details={"repo_root": repo.root},
        )
    link(conn, repo, name)
    return name


def resolve_target(
    conn: sqlite3.Connection,
    *,
    project: str | None,
    scope: str | None,
    ask: Asker | None,
    cwd: Path | None = None,
) -> tuple[str, str | None]:
    """Where new research goes: (scope_type, project_slug) as stored.

    --project wins, then --scope general, then the repo we are in, else general.
    """
    if project and scope:
        raise UsageError("use either --project <slug> or --scope general, not both")
    if project:
        return "project", validate_slug(project)
    if is_general(scope):
        return STORED_GENERAL, None
    if scope is not None:
        raise UsageError(f"invalid --scope {scope!r}; use general")
    slug = repo_project(conn, ask=ask, cwd=cwd)
    return ("project", slug) if slug else (STORED_GENERAL, None)


def resolve_view(
    conn: sqlite3.Connection,
    *,
    project: str | None,
    ask: Asker | None,
    cwd: Path | None = None,
) -> str | None:
    """For read-only views (next, inbox, search): the project to show, or None for everything.

    Outside a repo nothing is hidden, so the view covers every scope.
    """
    if project:
        return validate_slug(project)
    return repo_project(conn, ask=ask, cwd=cwd)
