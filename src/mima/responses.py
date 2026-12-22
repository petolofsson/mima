"""Common CLI and MCP JSON framing, warnings and storage errors."""

import json
import sqlite3
from typing import Any

from mima.db import BUSY_TIMEOUT_MS
from mima.errors import MimaError
from mima.framing import sanitise_data


def _with_freshness(conn: sqlite3.Connection | None, data: dict[str, Any]) -> dict[str, Any]:
    # MCP returns stdout alone. Include the warning even on empty searches
    # and failed lookups, without opening a connection for other commands.
    if warning := getattr(conn, "freshness_warning", None):
        # Put the warning before long pages that a caller might truncate.
        fields = data.copy()
        warnings = {"freshness_unverified": warning, **fields.pop("warnings", {})}
        return {"warnings": warnings, **fields}
    return data


def success(conn: sqlite3.Connection | None, data: dict[str, Any]) -> str:
    fields = sanitise_data(data)
    if warning := getattr(conn, "embedding_warning", None):
        fields = {"embedding_warning": warning, **fields}
    return json.dumps({"ok": True, **_with_freshness(conn, fields)}, ensure_ascii=False, separators=(",", ":"))


def failure(conn: sqlite3.Connection | None, error: MimaError) -> str:
    return json.dumps(_with_freshness(conn, sanitise_data(error.to_dict())), ensure_ascii=False, indent=2)


def storage_error(exc: OSError | sqlite3.Error) -> MimaError:
    if isinstance(exc, OSError):
        return MimaError(f"{exc.strerror or exc}: {exc.filename or ''}".rstrip(": "), code="os_error")
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in str(exc) or "busy" in str(exc)):
        seconds = f"{BUSY_TIMEOUT_MS / 1000:g}"
        return MimaError(
            f"the library is locked: another Mima command held it for over {seconds} seconds. "
            "Nothing was changed; run the command again.", code="library_busy")
    return MimaError(f"database error: {exc}", code="database_error")
