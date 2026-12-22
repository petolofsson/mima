"""The clipboard listener that `mima ask` starts, so nobody has to remember `mima wait`.

One listener per library (a lock file next to the database keeps it single). It covers every
project, since each answer's Mima-Request line names its request. It reads the clipboard only
while some request asked in the last LISTEN_WINDOW_S seconds is still waiting for an answer, and
then exits on its own. It never keeps what it reads apart from a digest of the last copy.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import IO

from mima import clipboard

LISTEN_WINDOW_S = 2 * 3600
DISABLE_ENV = "MIMA_NO_LISTEN"


def lock_path(db: Path) -> Path:
    return db.with_name(db.name + ".listen.lock")


def _open_lock(db: Path) -> IO:
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    return os.fdopen(os.open(lock_path(db), flags, 0o600), "a+")


def _lock(db: Path, *, clear: bool = False) -> IO:
    handle = _open_lock(db)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if clear:
            handle.truncate(0)
        return handle
    except BaseException:
        handle.close()
        raise


def acquire(db: Path) -> IO | None:
    """Hold the listener lock and clear any stop request left by an earlier owner."""
    try:
        return _lock(db, clear=True)
    except OSError:
        return None


def stop_requested(handle: IO) -> bool:
    return os.fstat(handle.fileno()).st_size > 0


def stop(db: Path, *, timeout_s: float = 5.0) -> IO | None:
    """Ask the current listener to exit at its next poll. Never signal a PID from disk."""
    try:
        return _lock(db)
    except BlockingIOError:
        with _open_lock(db) as request:
            request.write("stop\n")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            return _lock(db)
        except BlockingIOError:
            continue
    return None


def is_running(db: Path) -> bool:
    """Check contention without changing the state of a running listener."""
    try:
        with lock_path(db).open("r") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def can_listen() -> bool:
    """A poll-safe clipboard tool is installed and reaches the desktop, and listening is not turned off."""
    if os.environ.get(DISABLE_ENV):
        return False
    return bool(clipboard.installed_poll_tools()) and clipboard.desktop_reachable()


def start(db: Path, actor: str) -> bool:
    """Start a detached listener for this library unless one is running. True when one is listening."""
    if not can_listen():
        return False
    if is_running(db):
        return True
    if not os.access(lock_path(db).parent, os.W_OK):
        return False  # a read-only library (e.g. a sandbox): a listener could not import anyway
    env = {**os.environ, "MIMA_ACTOR": actor}
    try:
        subprocess.Popen([sys.executable, "-m", "mima", "--db", str(db), "listen"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True, env=env, cwd="/")
    except OSError:
        return False
    return True
