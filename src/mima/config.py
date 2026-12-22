"""Storage paths: where the library lives on this machine."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def expand(path: str | os.PathLike) -> Path:
    """Expand ~ and make absolute (without requiring existence)."""
    return Path(os.path.expanduser(os.fspath(path))).resolve(strict=False)


def _installation_name() -> str:
    """An upgraded installation can keep its original data and answer namespace."""
    path = Path.home() / ".config/mima/previous-name"
    try:
        name = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "mima"
    if not (name.isascii() and name.isalpha() and name.islower() and len(name) <= 64):
        raise ValueError(f"Expected a lowercase installation name in {path}")
    return name


INSTALLATION = _installation_name()
NAMES = ("mima",) if INSTALLATION == "mima" else ("mima", INSTALLATION)


def default_db_path() -> Path:
    if sys.platform == "darwin":
        return expand("~/Library/Application Support") / INSTALLATION / f"{INSTALLATION}.db"
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return expand(base) / INSTALLATION / f"{INSTALLATION}.db"


def resolve_db_path(cli_value: str | None) -> Path:
    if cli_value:
        return expand(cli_value)
    if os.environ.get("MIMA_DB"):
        return expand(os.environ["MIMA_DB"])
    return default_db_path()
