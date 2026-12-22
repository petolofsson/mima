"""Opt-in structured stderr events. Never include queries, documents or credentials."""

import json
import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TextIO

_stream: ContextVar[TextIO | None] = ContextVar("diagnostic_stream", default=None)


def enabled() -> bool:
    return os.environ.get("MIMA_DEBUG") == "1"


@contextmanager
def preserve_stderr():
    """MCP captures the CLI's output. Keep debug events outside that capture."""
    token = _stream.set(sys.stderr)
    try:
        yield
    finally:
        _stream.reset(token)


def event(name: str, **fields: str | int | float | None) -> None:
    if enabled():
        try:
            print(json.dumps({"event": name, **fields}, separators=(",", ":"), allow_nan=False),
                  file=_stream.get() or sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # A closed stream or non-finite score must not affect retrieval.
