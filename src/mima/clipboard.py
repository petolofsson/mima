"""Copy to and paste from the system clipboard with whatever tool is installed.

No dependency is required: each known tool is tried in turn, and a missing or failing one is
skipped. Linux (Wayland, X11) and macOS are covered; Windows is not supported.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping

# (program, arguments, encoding of the text it takes)
COPY_TOOLS = (
    ("wl-copy", [], "utf-8"),
    ("xclip", ["-selection", "clipboard"], "utf-8"),
    ("xsel", ["--clipboard", "--input"], "utf-8"),
    ("pbcopy", [], "utf-8"),
)
PASTE_TOOLS = (
    ("wl-paste", ["--type", "text", "--no-newline"], "utf-8"),
    ("xclip", ["-selection", "clipboard", "-o"], "utf-8"),
    ("xsel", ["--clipboard", "--output"], "utf-8"),
    ("pbpaste", [], "utf-8"),
)
COPY_NAMES = ", ".join(name for name, _, _ in COPY_TOOLS)
PASTE_NAMES = ", ".join(name for name, _, _ in PASTE_TOOLS)


def copy(text: str) -> str | None:
    """Put ``text`` on the clipboard; returns the tool used, or None when none worked."""
    for name, args, encoding in COPY_TOOLS:
        path = shutil.which(name)
        if path is None:
            continue
        try:
            subprocess.run([path, *args], input=text.encode(encoding), check=True, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return name
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def is_gnome_wayland(env: Mapping[str, str] | None = None) -> bool:
    """A GNOME (Mutter) Wayland session: no data-control protocol, so wl-paste has to grab focus."""
    env = os.environ if env is None else env
    wayland = env.get("XDG_SESSION_TYPE") == "wayland" or bool(env.get("WAYLAND_DISPLAY"))
    desktops = env.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    return wayland and "GNOME" in desktops


def poll_tools(env: Mapping[str, str] | None = None) -> tuple[tuple[str, list[str], str], ...]:
    """The paste tools safe to run once a second: on GNOME Wayland, wl-paste is left out.

    There it reads by opening a popup that takes focus, which once a second flashes the dock,
    raises notices and can hang. xclip/xsel read through XWayland without taking focus.
    """
    if is_gnome_wayland(env):
        return tuple(t for t in PASTE_TOOLS if t[0] != "wl-paste")
    return PASTE_TOOLS


def installed_poll_tools(env: Mapping[str, str] | None = None) -> list[str]:
    """The names of the poll-safe paste tools that are installed."""
    return [name for name, _, _ in poll_tools(env) if shutil.which(name)]


def _wayland_reachable(env: Mapping[str, str]) -> bool:
    name = env.get("WAYLAND_DISPLAY")
    if not name:
        return False
    sock = name if os.path.isabs(name) else os.path.join(env.get("XDG_RUNTIME_DIR", ""), name)
    return os.path.exists(sock)


def _x11_reachable(env: Mapping[str, str]) -> bool:
    display = env.get("DISPLAY", "")
    if not display:
        return False
    host, _, rest = display.rpartition(":")
    if host not in ("", "unix"):
        return True  # a display on another host (e.g. SSH forwarding): cannot check, assume it works
    number = rest.split(".")[0]
    return os.path.exists(f"/tmp/.X11-unix/X{number}")


def desktop_reachable(env: Mapping[str, str] | None = None, *, platform: str | None = None) -> bool:
    """Can a polling paste tool reach a desktop session from here?

    False in a tmux, herdr or SSH session started outside the current login, where the display
    variables are missing or point at a session that is gone.
    """
    env = os.environ if env is None else env
    if (platform or sys.platform) == "darwin":
        return True
    if is_gnome_wayland(env):
        return _x11_reachable(env)  # polling there goes through XWayland only
    return _wayland_reachable(env) or _x11_reachable(env)


def paste(*, polling: bool = False) -> tuple[str | None, bytes | None]:
    """The clipboard's text as (tool, bytes), or (None, None) when no tool worked.

    ``polling`` (for `mima wait`) uses only the tools safe to run over and over. A tool that
    returns nothing is not taken at its word while another one is installed: on a mixed desktop
    (XWayland) one of them can see an empty clipboard that the other one does not.
    """
    empty: str | None = None
    for name, args, _ in (poll_tools() if polling else PASTE_TOOLS):
        path = shutil.which(name)
        if path is None:
            continue
        try:
            proc = subprocess.run([path, *args], check=True, timeout=5, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.stdout:
            return name, proc.stdout
        empty = empty or name
    return (empty, b"") if empty else (None, None)
