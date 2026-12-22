"""SQLite storage: connection setup, schema, and transactions."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from mima import SCHEMA_VERSION
from mima.errors import MimaError

BUSY_TIMEOUT_MS = 5000

# Kept for the schema only: the sharing feature is gone, its tables stay so older libraries open.
SHARE_PAYLOAD_KEYS = (
    "title",
    "problem",
    "when_applies",
    "how_to_try",
    "result_kind",
    "result_text",
    "limits",
    "example_prompt",
    "tags",
    "concepts",
    "last_tested_at",
    "attribution",
    "reuse_terms",
    "approved_citations",
)
_ALLOWLIST_SQL = ", ".join(f"'{k}'" for k in SHARE_PAYLOAD_KEYS)

SCHEMA_SQL = f"""
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '{SCHEMA_VERSION}');

CREATE TABLE IF NOT EXISTS requests (
    id              TEXT PRIMARY KEY CHECK (id GLOB 'req_*'),
    scope_type      TEXT NOT NULL CHECK (scope_type IN ('project', 'personal')),
    project_slug    TEXT,
    question        TEXT NOT NULL,
    prompt_text     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL,
    ingestion_state TEXT NOT NULL DEFAULT 'awaiting_report'
                    CHECK (ingestion_state IN ('awaiting_report', 'ingested')),
    CHECK ((scope_type = 'project') = (project_slug IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_requests_project ON requests(project_slug);

CREATE TABLE IF NOT EXISTS reports (
    id              TEXT PRIMARY KEY CHECK (id GLOB 'rep_*'),
    request_id      TEXT REFERENCES requests(id),
    scope_type      TEXT NOT NULL CHECK (scope_type IN ('project', 'personal')),
    project_slug    TEXT,
    raw_bytes       BLOB NOT NULL,
    content_sha256  TEXT NOT NULL CHECK (length(content_sha256) = 64),
    source_filename TEXT,
    provider_label  TEXT,
    imported_at     TEXT NOT NULL,
    imported_by     TEXT NOT NULL,
    review_state    TEXT NOT NULL DEFAULT 'unreviewed' CHECK (review_state IN ('unreviewed', 'reviewed')),
    reviewed_at     TEXT,
    reviewed_by     TEXT,
    digest_json     TEXT CHECK (digest_json IS NULL OR json_valid(digest_json)),
    CHECK ((scope_type = 'project') = (project_slug IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_request_sha
    ON reports(request_id, content_sha256) WHERE request_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_standalone_sha
    ON reports(scope_type, COALESCE(project_slug, ''), content_sha256) WHERE request_id IS NULL;
CREATE INDEX IF NOT EXISTS ix_reports_project ON reports(project_slug, review_state);

CREATE TABLE IF NOT EXISTS decisions (
    id                     TEXT PRIMARY KEY CHECK (id GLOB 'dec_*'),
    project_slug           TEXT NOT NULL,
    choice                 TEXT NOT NULL,
    rationale              TEXT NOT NULL,
    rules_out              TEXT,
    status                 TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
    supersedes_decision_id TEXT REFERENCES decisions(id),
    created_at             TEXT NOT NULL,
    created_by             TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_decisions_supersedes
    ON decisions(supersedes_decision_id) WHERE supersedes_decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_decisions_project ON decisions(project_slug, status);

CREATE TABLE IF NOT EXISTS card_revisions (
    card_id                 TEXT NOT NULL REFERENCES cards(id),
    revision                INTEGER NOT NULL CHECK (revision >= 1),
    title                   TEXT NOT NULL,
    problem                 TEXT NOT NULL,
    when_applies            TEXT NOT NULL,
    how_to_try              TEXT NOT NULL,
    result_kind             TEXT NOT NULL CHECK (result_kind IN ('observed', 'hypothesis')),
    result_text             TEXT NOT NULL,
    limits                  TEXT NOT NULL,
    example_prompt          TEXT,
    tags_json               TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tags_json) AND json_type(tags_json) = 'array'),
    concepts_json           TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(concepts_json) AND json_type(concepts_json) = 'array'),
    public_citations_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(public_citations_json) AND json_type(public_citations_json) = 'array'),
    private_provenance_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(private_provenance_json) AND json_type(private_provenance_json) = 'array'),
    last_tested_at          TEXT,
    last_edited_at          TEXT NOT NULL,
    edited_by               TEXT NOT NULL,
    PRIMARY KEY (card_id, revision)
);

CREATE TABLE IF NOT EXISTS decision_evidence (
    id            INTEGER PRIMARY KEY,
    decision_id   TEXT NOT NULL REFERENCES decisions(id),
    report_id     TEXT REFERENCES reports(id),
    card_id       TEXT,
    card_revision INTEGER,
    FOREIGN KEY (card_id, card_revision) REFERENCES card_revisions(card_id, revision),
    CHECK ((report_id IS NOT NULL AND card_id IS NULL AND card_revision IS NULL)
        OR (report_id IS NULL AND card_id IS NOT NULL AND card_revision IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_evidence_report
    ON decision_evidence(decision_id, report_id) WHERE report_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_evidence_card
    ON decision_evidence(decision_id, card_id, card_revision) WHERE card_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS implementations (
    id          TEXT PRIMARY KEY CHECK (id GLOB 'imp_*'),
    decision_id TEXT NOT NULL REFERENCES decisions(id),
    repo        TEXT NOT NULL,
    change_ref  TEXT NOT NULL,
    verify_cmd  TEXT,
    notes       TEXT,
    created_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_impl_decision ON implementations(decision_id);

CREATE TABLE IF NOT EXISTS verifications (
    id                TEXT PRIMARY KEY CHECK (id GLOB 'ver_*'),
    implementation_id TEXT NOT NULL REFERENCES implementations(id),
    status            TEXT NOT NULL CHECK (status IN ('pass', 'fail', 'partial')),
    notes             TEXT,
    proof_json        TEXT CHECK (proof_json IS NULL OR json_valid(proof_json)),
    verified_at       TEXT NOT NULL,
    verified_by       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ver_impl ON verifications(implementation_id);

CREATE TABLE IF NOT EXISTS cards (
    id                       TEXT PRIMARY KEY CHECK (id GLOB 'card_*'),
    scope                    TEXT NOT NULL DEFAULT 'owner' CHECK (scope = 'owner'),
    origin                   TEXT NOT NULL CHECK (origin IN ('local', 'imported')),
    current_revision         INTEGER NOT NULL CHECK (current_revision >= 1),
    imported_edition_id      TEXT,
    imported_edition_version INTEGER,
    imported_attribution     TEXT,
    imported_reuse_terms     TEXT,
    created_at               TEXT NOT NULL,
    created_by               TEXT NOT NULL,
    CHECK ((origin = 'imported') = (imported_edition_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cards_imported_edition
    ON cards(imported_edition_id, imported_edition_version)
    WHERE imported_edition_id IS NOT NULL AND imported_edition_version IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_cards_imported_lineage
    ON cards(imported_edition_id) WHERE imported_edition_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS share_editions (
    id                   TEXT NOT NULL CHECK (id GLOB 'ed_*'),
    edition_version      INTEGER NOT NULL DEFAULT 1 CHECK (edition_version >= 1),
    source_card_id       TEXT,
    source_card_revision INTEGER,
    share_type           TEXT NOT NULL CHECK (share_type IN ('private', 'public')),
    state                TEXT NOT NULL DEFAULT 'draft'
                         CHECK (state IN ('draft', 'exported', 'published', 'unpublished')),
    payload_json         TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    frozen_at            TEXT,
    created_by           TEXT NOT NULL,
    PRIMARY KEY (id, edition_version),
    FOREIGN KEY (source_card_id, source_card_revision) REFERENCES card_revisions(card_id, revision),
    CHECK ((state = 'draft') = (frozen_at IS NULL))
);

CREATE TABLE IF NOT EXISTS scan_cache (
    file_path  TEXT PRIMARY KEY,
    file_size  INTEGER NOT NULL,
    mtime_ns   INTEGER NOT NULL,
    status     TEXT NOT NULL,
    reason     TEXT,
    report_id  TEXT,
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_items (
    rowid        INTEGER PRIMARY KEY,
    item_key     TEXT NOT NULL UNIQUE,
    item_type    TEXT NOT NULL CHECK (item_type IN
                 ('active_decision', 'superseded_decision', 'use_case_card', 'finding', 'unreviewed_report', 'request')),
    scope        TEXT NOT NULL CHECK (scope IN ('project', 'personal', 'owner')),
    project_slug TEXT,
    date         TEXT,
    title        TEXT NOT NULL,
    tags_json    TEXT NOT NULL DEFAULT '[]',
    trust        TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    title, body, tags, concepts, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS report_sections (
    id          INTEGER PRIMARY KEY,
    report_id   TEXT NOT NULL REFERENCES reports(id),
    heading     TEXT NOT NULL,
    level       INTEGER NOT NULL,
    char_offset INTEGER NOT NULL,
    body        TEXT NOT NULL,
    UNIQUE (report_id, char_offset)
);
CREATE INDEX IF NOT EXISTS ix_report_sections_report ON report_sections(report_id);

CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
    heading, body, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS graph_nodes (
    node_key     TEXT PRIMARY KEY,
    node_type    TEXT NOT NULL,
    scope        TEXT NOT NULL,
    project_slug TEXT,
    weight       REAL NOT NULL DEFAULT 1.0,
    vec          BLOB,
    embed_model  TEXT,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_graph_nodes_scope ON graph_nodes(scope, project_slug);

CREATE TABLE IF NOT EXISTS graph_edges (
    src_key TEXT NOT NULL,
    dst_key TEXT NOT NULL,
    kind    TEXT NOT NULL,
    weight  REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (src_key, dst_key, kind)
);
CREATE INDEX IF NOT EXISTS ix_graph_edges_dst ON graph_edges(dst_key);

-- Immutability guards (defence in depth; the application never attempts these).
CREATE TRIGGER IF NOT EXISTS trg_reports_bytes_immutable
BEFORE UPDATE ON reports
WHEN NEW.raw_bytes IS NOT OLD.raw_bytes OR NEW.content_sha256 IS NOT OLD.content_sha256
  OR NEW.id IS NOT OLD.id OR NEW.request_id IS NOT OLD.request_id
BEGIN SELECT RAISE(ABORT, 'report bytes are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_reports_no_delete
BEFORE DELETE ON reports
BEGIN SELECT RAISE(ABORT, 'reports cannot be deleted'); END;

CREATE TRIGGER IF NOT EXISTS trg_card_revisions_no_update
BEFORE UPDATE ON card_revisions
BEGIN SELECT RAISE(ABORT, 'card revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_card_revisions_no_delete
BEFORE DELETE ON card_revisions
BEGIN SELECT RAISE(ABORT, 'card revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_decisions_record_immutable
BEFORE UPDATE ON decisions
WHEN NEW.id IS NOT OLD.id OR NEW.project_slug IS NOT OLD.project_slug
  OR NEW.choice IS NOT OLD.choice OR NEW.rationale IS NOT OLD.rationale
  OR NEW.supersedes_decision_id IS NOT OLD.supersedes_decision_id
  OR NEW.created_at IS NOT OLD.created_at OR NEW.created_by IS NOT OLD.created_by
  OR (OLD.status = 'superseded' AND NEW.status = 'active')
BEGIN SELECT RAISE(ABORT, 'decision records are immutable (only active -> superseded is allowed)'); END;

CREATE TRIGGER IF NOT EXISTS trg_evidence_no_update
BEFORE UPDATE ON decision_evidence
BEGIN SELECT RAISE(ABORT, 'decision evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_evidence_no_delete
BEFORE DELETE ON decision_evidence
BEGIN SELECT RAISE(ABORT, 'decision evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_payload_allowlist_insert
BEFORE INSERT ON share_editions
WHEN json_valid(NEW.payload_json) = 0
  OR json_type(NEW.payload_json) <> 'object'
  OR EXISTS (SELECT 1 FROM json_each(NEW.payload_json) WHERE key NOT IN ({_ALLOWLIST_SQL}))
BEGIN SELECT RAISE(ABORT, 'share payload contains non-allowlisted keys'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_payload_allowlist_update
BEFORE UPDATE OF payload_json ON share_editions
WHEN json_valid(NEW.payload_json) = 0
  OR json_type(NEW.payload_json) <> 'object'
  OR EXISTS (SELECT 1 FROM json_each(NEW.payload_json) WHERE key NOT IN ({_ALLOWLIST_SQL}))
BEGIN SELECT RAISE(ABORT, 'share payload contains non-allowlisted keys'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_frozen_immutable
BEFORE UPDATE ON share_editions
WHEN OLD.frozen_at IS NOT NULL AND (
       NEW.payload_json IS NOT OLD.payload_json
    OR NEW.frozen_at IS NOT OLD.frozen_at
    OR NEW.id IS NOT OLD.id
    OR NEW.edition_version IS NOT OLD.edition_version
    OR NEW.share_type IS NOT OLD.share_type
    OR NEW.source_card_id IS NOT OLD.source_card_id
    OR NEW.source_card_revision IS NOT OLD.source_card_revision)
BEGIN SELECT RAISE(ABORT, 'frozen share editions are immutable'); END;

-- Schema 2: which git repo belongs to which project. Matched on the repo's top folder first,
-- then on its remote address (so a moved or re-cloned repo still finds its project).
CREATE TABLE IF NOT EXISTS repo_links (
    repo_root    TEXT PRIMARY KEY,
    remote_url   TEXT,
    project_slug TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_repo_links_remote ON repo_links(remote_url);

COMMIT;
"""

REQUIRED_TABLES = (
    "meta",
    "requests",
    "reports",
    "decisions",
    "decision_evidence",
    "implementations",
    "verifications",
    "cards",
    "card_revisions",
    "share_editions",
    "scan_cache",
    "search_items",
    "search_fts",
)


class DatabaseUnavailable(MimaError):
    exit_code = 1
    code = "database_error"


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")


class MimaConnection(sqlite3.Connection):
    """A connection that knows its library file and whether it could only be opened read-only."""

    path: Path
    read_only = False
    freshness_warning: str | None = None
    embedding_warning: str | None = None


class LibraryReadOnly(MimaError):
    exit_code = 1
    code = "library_read_only"


# Errors that mean "this process may not write there" (a sandbox, a read-only folder or disk).
_READ_ONLY_ERRORS = ("SQLITE_READONLY", "SQLITE_CANTOPEN", "SQLITE_PERM", "SQLITE_AUTH")


def _read_only_hint(path: Path) -> str:
    return (
        f"the library {path} cannot be written from here (its folder is read-only, or a sandbox "
        "only allows writing inside the project). Run this command outside the sandbox, allow "
        f"writes to {path.parent}, or point $MIMA_DB at a library this process may write"
    )


def _open(path: Path, uri: str | None = None) -> MimaConnection:
    conn = sqlite3.connect(uri or str(path), uri=uri is not None, timeout=BUSY_TIMEOUT_MS / 1000,
                           isolation_level=None, factory=MimaConnection)
    conn.path = path
    _configure(conn)
    return conn


def _immutable_warning(path: Path) -> str | None:
    """Only the immutable fallback ignores the WAL. Size cannot tell us what changed."""
    try:
        if Path(f"{path}-wal").stat().st_size == 0:
            return None
    except FileNotFoundError:
        return None
    except OSError:
        pass  # Cannot rule out a nonempty log.
    return (
        "This snapshot ignores the SQLite WAL and may omit committed changes. "
        "Before acting on current decisions, recheck where SQLite can read the WAL."
    )


def _open_read_only(path: Path) -> MimaConnection:
    """Open an existing library without writing to it. Only used when a normal open has failed.

    A plain read-only open is tried first: it takes locks and reads the WAL, so it sees what the
    answer listener (or any other process) has written but not yet checkpointed. Where even that
    fails (no -shm file and no right to create one), `immutable=1` opens it without writing
    anything; that takes no locks and ignores the WAL, so recent writes may be missing.
    """
    resolved = path.resolve()
    uri = resolved.as_uri()
    conn = None
    for query in ("mode=ro", "mode=ro&immutable=1"):
        try:
            conn = _open(path, f"{uri}?{query}")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            break
        except sqlite3.DatabaseError:
            if conn is not None:
                conn.close()
                conn = None
            if query.endswith("immutable=1"):
                raise
    conn.read_only = True
    if query.endswith("immutable=1"):
        conn.freshness_warning = _immutable_warning(resolved)
    if version != SCHEMA_VERSION:
        conn.close()
        raise LibraryReadOnly(
            f"{_read_only_hint(path)}; its schema (version {version}) also needs upgrading to {SCHEMA_VERSION}, "
            "which takes one run that may write",
            details={"db": str(path)},
        )
    return conn


def connect(path: Path) -> MimaConnection:
    """Open (creating if needed) the Mima database in WAL mode with the current schema.

    If this process may not write there (a sandbox or a read-only folder), an existing library
    is opened read-only instead: reading works and every write fails with `library_read_only`.
    """
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass
    except OSError:
        if not path.is_file():
            raise LibraryReadOnly(f"no library at {path}, and {_read_only_hint(path)}", details={"db": str(path)}) from None
    conn = None
    try:
        conn = _open(path)
        conn.execute("PRAGMA journal_mode = WAL").fetchone()
        ensure_schema(conn)
    except sqlite3.DatabaseError as exc:
        if conn is not None:
            conn.close()
        name = getattr(exc, "sqlite_errorname", "") or ""
        if name.startswith(_READ_ONLY_ERRORS):
            if path.is_file():
                try:
                    ro = _open_read_only(path)
                except sqlite3.DatabaseError:
                    pass
                else:
                    print(f"mima: read-only: {_read_only_hint(path)}.", file=sys.stderr)
                    if ro.freshness_warning:
                        print(f"mima: warning: {ro.freshness_warning}", file=sys.stderr)
                    return ro
            first = f"cannot open {path}" if path.is_file() else f"no library at {path}"
            raise LibraryReadOnly(f"{first}, and {_read_only_hint(path)}", details={"db": str(path), "sqlite": name}) from None
        raise DatabaseUnavailable(
            f"cannot open database {path}: {exc} (restore a backup with `mima library restore <backup>`)",
            details={"db": str(path)},
        ) from None
    return conn


def _add_column_if_missing(conn: sqlite3.Connection, table: str, col: str, col_type: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")


def _local_installed() -> bool:
    return importlib.util.find_spec("fastembed") is not None


def ensure_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise DatabaseUnavailable(
            f"database schema version {version} is newer than this Mima supports ({SCHEMA_VERSION})"
        )
    try:
        conn.executescript(SCHEMA_SQL)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    # The version is written in the same transaction as the data upgrade, so an upgrade that fails
    # halfway leaves the old version behind and runs again next time (the script above is idempotent).
    with write_tx(conn):
        # Only a new library gets the local extra's default. Installing the
        # extra cannot change providers on an existing library.
        if version == 0:
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('embedding_provider', ?)", ("local" if _local_installed() else "off",))
        if 0 < version < 5:  # version 5: rules_out, verify_cmd, verification proof_json
            _add_column_if_missing(conn, "decisions", "rules_out", "TEXT")
            _add_column_if_missing(conn, "implementations", "verify_cmd", "TEXT")
            _add_column_if_missing(conn, "verifications", "proof_json", "TEXT")
        if 0 < version < 3:  # version 3: decisions carry tags in search; index the ones recorded before
            from mima import index

            for (dec_id,) in conn.execute("SELECT id FROM decisions").fetchall():
                index.index_decision(conn, dec_id)
        if 0 < version < 4:  # version 4: section FTS5 + weighted graph nodes/edges
            from mima import index

            for (rep_id,) in conn.execute("SELECT id FROM reports").fetchall():
                index.index_report(conn, rep_id)
            for (dec_id,) in conn.execute("SELECT id FROM decisions").fetchall():
                index.index_decision(conn, dec_id)
        if 4 <= version < 6:  # version 6: add rules_out to the existing keyword index
            from mima import index

            for (dec_id,) in conn.execute("SELECT id FROM decisions WHERE rules_out IS NOT NULL").fetchall():
                index.index_decision(conn, dec_id, sync_graph=False)
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),))
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialised write transaction (BEGIN IMMEDIATE + busy_timeout)."""
    if getattr(conn, "read_only", False):
        raise LibraryReadOnly(f"nothing was changed: {_read_only_hint(conn.path)}", details={"db": str(conn.path)})
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorname", "").startswith("SQLITE_READONLY") and hasattr(conn, "path"):
            raise LibraryReadOnly(_read_only_hint(conn.path), details={"db": str(conn.path)}) from None
        raise
    try:
        yield conn
    except BaseException:
        # SQLite rolls some failures back by itself (disk full, I/O errors); a second ROLLBACK
        # would then raise "no transaction is active" and hide the error that matters.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def known_project_slugs(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT project_slug FROM requests WHERE project_slug IS NOT NULL
        UNION SELECT project_slug FROM reports WHERE project_slug IS NOT NULL
        UNION SELECT project_slug FROM decisions
        UNION SELECT project_slug FROM repo_links
        ORDER BY 1
        """
    ).fetchall()
    return [r[0] for r in rows]
