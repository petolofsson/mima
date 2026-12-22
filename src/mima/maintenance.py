"""Backup and restore of the single-file SQLite library."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mima import SCHEMA_VERSION, listener
from mima.db import REQUIRED_TABLES
from mima.errors import ConfirmationRequired, Conflict, NotFound, ValidationError

COUNT_TABLES = ("requests", "reports", "decisions", "implementations", "verifications", "search_items")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNT_TABLES}


def validate_library(conn: sqlite3.Connection) -> dict[str, int]:
    """Raise ValidationError unless `conn` is an intact Mima library; return row counts."""
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise ValidationError(f"integrity_check failed: {result}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if not 1 <= version <= SCHEMA_VERSION:  # older libraries are upgraded when next opened
            raise ValidationError(f"unsupported schema version {version} (expected {SCHEMA_VERSION})")
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}
        missing = set(REQUIRED_TABLES) - names
        if version == SCHEMA_VERSION:
            missing |= {"graph_nodes", "graph_edges", "sections_fts", "report_sections", "repo_links"} - names
        if missing:
            raise ValidationError(f"not a Mima library: missing tables {', '.join(missing)}")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValidationError("broken references in library")
        for rid, raw, expected in conn.execute("SELECT id, raw_bytes, content_sha256 FROM reports"):
            if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != expected:
                raise ValidationError(f"stored report checksum mismatch for {rid}")
        if version == SCHEMA_VERSION:
            conn.execute("INSERT INTO sections_fts(sections_fts) VALUES ('integrity-check')")
        conn.execute("INSERT INTO search_fts(search_fts) VALUES ('integrity-check')")
        items = conn.execute("SELECT COUNT(*) FROM search_items").fetchone()[0]
        fts = conn.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0]
        if items != fts:
            raise ValidationError(f"search index mismatch: {items} items vs {fts} full-text rows")
        return _counts(conn)
    except sqlite3.DatabaseError as exc:
        raise ValidationError(f"not a valid Mima library: {exc}") from None


def _copy_into(src: sqlite3.Connection, dest_path: Path) -> sqlite3.Connection:
    dst = sqlite3.connect(str(dest_path), isolation_level=None)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE").fetchone()
        return dst
    except BaseException:
        dst.close()
        raise


def backup(conn: sqlite3.Connection, dest: Path) -> dict[str, Any]:
    dest = Path(os.path.abspath(dest))
    if dest.exists() or dest.is_symlink():
        raise Conflict(f"backup destination already exists: {dest}; choose a new file name")
    if not dest.parent.is_dir():
        raise NotFound(f"backup directory does not exist: {dest.parent}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        dst = _copy_into(conn, tmp)
        try:
            counts = validate_library(dst)
        finally:
            dst.close()
        try:
            os.link(tmp, dest)  # Atomic publication, even if another backup just finished.
        except FileExistsError:
            raise Conflict(f"backup destination already exists: {dest}") from None
    finally:
        tmp.unlink(missing_ok=True)
    return {"backup": str(dest), "bytes": dest.stat().st_size, "sha256": _sha256(dest),
            "schema_version": SCHEMA_VERSION, "counts": counts, "integrity": "ok"}


def restore(db_path: Path, src: Path, *, yes: bool) -> dict[str, Any]:
    src = Path(os.path.abspath(src))
    db_path = Path(os.path.abspath(db_path))
    if not src.is_file():
        raise NotFound(f"backup not found: {src}")
    if db_path.exists() and src.samefile(db_path):
        raise Conflict("the backup and the live database are the same file")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{db_path.name}.restore-", suffix=".tmp", dir=db_path.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            source = sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, isolation_level=None)
        except sqlite3.Error as exc:
            raise ValidationError(f"cannot open backup {src}: {exc}") from None
        try:
            try:
                dst = _copy_into(source, tmp)
            except sqlite3.DatabaseError as exc:
                raise ValidationError(f"not a valid Mima backup: {exc}") from None
        finally:
            source.close()
        try:
            counts = validate_library(dst)
        finally:
            dst.close()
        if not yes:
            raise ConfirmationRequired(
                f"restore will replace {db_path} with {src}; re-run with --yes to confirm",
                details={"db": str(db_path), "backup": str(src), "counts": counts},
            )
        # A running answer listener keeps the old file open and would go on importing into it:
        # stop it, and hold its lock so no new one starts until the new file is in place.
        listen_lock = listener.stop(db_path)
        if listen_lock is None:
            raise Conflict(
                "the answer listener for this library is still running and could not be stopped; "
                "nothing changed. Try again in a moment",
                details={"db": str(db_path), "lock": str(listener.lock_path(db_path))},
            )
        try:
            previous = _swap_in(db_path, tmp)
        finally:
            listen_lock.close()
    finally:
        tmp.unlink(missing_ok=True)
    return {"restored": str(db_path), "from": str(src), "previous_db_saved_as": str(previous) if previous else None,
            "counts": counts, "integrity": "ok"}


def _swap_in(db_path: Path, tmp: Path) -> Path | None:
    """Keep live SQLite handles on the same inode and publish in one transaction."""
    sidecars = [Path(f"{db_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    if not db_path.exists():
        if any(path.exists() for path in sidecars):
            raise Conflict("database is missing but SQLite sidecars remain. Recover them before restoring")
        try:
            os.link(tmp, db_path)
        except FileExistsError:
            raise Conflict("another process created the library during restore") from None
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    previous = db_path.with_name(f"{db_path.name}.pre-restore-{stamp}.bak")
    with closing(sqlite3.connect(db_path, isolation_level=None, timeout=0)) as live:
        try:
            # Exclusive locking mode retains the lock after ROLLBACK and
            # prevents writes between saving the old snapshot and installing the new one.
            live.execute("PRAGMA locking_mode=EXCLUSIVE")
            live.execute("BEGIN EXCLUSIVE")
            live.execute("ROLLBACK")
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise Conflict("library in use. Close other connections before restoring") from None
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_NOTADB:
                raise
            if any(path.exists() for path in sidecars):
                raise Conflict("damaged library has SQLite sidecars. Preserve them before restoring") from None
            # A non-SQLite file cannot accept the online backup API.
            os.link(db_path, previous)
            os.replace(tmp, db_path)
            return previous
        previous.touch(mode=0o600, exist_ok=False)
        _copy_into(live, previous).close()
        with closing(sqlite3.connect(tmp)) as staged:
            staged.backup(live)
    return previous


def reindex(conn: sqlite3.Connection, *, all_items: bool = False, provider: str | None = None) -> dict[str, Any]:
    """Select the work and publish the provider and its vectors in one transaction."""
    from mima import graph, providers
    from mima.db import write_tx

    with write_tx(conn):
        if provider is not None:
            if provider not in providers.PROVIDERS:
                raise ValidationError("unknown embedding provider")
            if provider != "off" and not all_items:
                raise ValidationError("use --all with --provider to rebuild the whole library")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('embedding_provider',?)", (provider,))
            if provider == "off":
                return {"embedding_provider": "off"}
            # Test a constant before sending library text or starting a lengthy rebuild.
            probe = graph.embed_for(conn, ["Mima provider check"])
            if not probe:
                raise ValidationError(
                    f"{provider} embeddings unavailable. Check the provider settings, dependencies and "
                    "MIMA_NO_EMBED. The provider change was rolled back."
                )
        result = _rebuild(conn, all_items=all_items, strict=provider is not None)
        if provider is not None:
            shapes = conn.execute(
                "SELECT DISTINCT embed_model, length(vec) FROM graph_nodes"
            ).fetchall()
            expected = (probe[0], len(probe[1][0]))
            if result.get("missing_vectors") or any(tuple(shape) != expected for shape in shapes):
                raise ValidationError("incomplete or incompatible vectors, provider change rolled back")
            result["embedding_provider"] = provider
        return result


def _rebuild(conn: sqlite3.Connection, *, all_items: bool, strict: bool) -> dict[str, Any]:
    from mima import graph, index

    incomplete = []
    if all_items:
        reps = [r[0] for r in conn.execute("SELECT id FROM reports ORDER BY imported_at, rowid").fetchall()]
        decs = [d[0] for d in conn.execute("SELECT id FROM decisions ORDER BY created_at, rowid").fetchall()]
    else:
        reps = [
            r[0]
            for r in conn.execute(
                "SELECT r.id FROM reports r LEFT JOIN graph_nodes g ON g.node_key = r.id "
                "WHERE g.vec IS NULL ORDER BY r.imported_at, r.rowid"
            ).fetchall()
        ]
        incomplete = conn.execute(
            """SELECT r.id, r.scope_type, r.project_slug FROM reports r
               JOIN graph_nodes g ON g.node_key=r.id WHERE g.vec IS NOT NULL AND EXISTS (
                   SELECT 1 FROM report_sections s LEFT JOIN graph_nodes child
                     ON child.node_key = 'sec:' || s.report_id || ':' || s.char_offset
                   WHERE s.report_id=r.id AND child.vec IS NULL
               ) ORDER BY r.imported_at, r.rowid"""
        ).fetchall()
        decs = [
            d[0]
            for d in conn.execute(
                "SELECT d.id FROM decisions d LEFT JOIN graph_nodes g ON g.node_key = d.id "
                "WHERE g.vec IS NULL ORDER BY d.created_at, d.rowid"
            ).fetchall()
        ]
    unembedded = 0
    # Report tags are unchanged. Decisions have their own work list.
    for rid in reps:
        if not index.index_report(conn, rid, refresh_decisions=False, refresh_edges=not all_items):
            if strict:
                raise ValidationError("report embedding failed, provider change rolled back")
            unembedded += 1
    for rep in incomplete:
        if not graph.backfill_sections(conn, rep):
            unembedded += 1
    for did in decs:
        if not index.index_decision(conn, did, refresh_edges=not all_items):
            if strict:
                raise ValidationError("decision embedding failed, provider change rolled back")
            unembedded += 1
    if all_items:
        graph.rebuild_similar_edges(conn)
    vec_nodes = conn.execute("SELECT COUNT(*) FROM graph_nodes WHERE vec IS NOT NULL").fetchone()[0]
    missing = dict(conn.execute(
        "SELECT node_type, count(*) FROM graph_nodes WHERE vec IS NULL GROUP BY node_type"
    ))
    sim_edges = conn.execute("SELECT COUNT(*) FROM graph_edges WHERE kind = 'similar_to'").fetchone()[0]
    return {
        "reports_reindexed": len(reps) + len(incomplete),
        "decisions_reindexed": len(decs),
        "vector_nodes": vec_nodes,
        **({"items_without_new_vectors": unembedded} if unembedded else {}),
        **({"missing_vectors": missing} if missing else {}),
        "similar_edges": sim_edges,
    }
