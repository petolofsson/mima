"""Shared Click options, connection lifetime, prompts and presentation."""

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

import click

from mima import projects, responses
from mima.config import resolve_db_path
from mima.db import connect
from mima.errors import MimaError, NotFound, ValidationError
from mima.framing import frame_text, sanitise_data, sanitise_text
from mima.util import to_text

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"], "max_content_width": 100}
META = "mima."


# --------------------------------------------------------------------------- global options


def _store(name: str):
    def callback(ctx: click.Context, param: click.Parameter, value: Any) -> Any:
        if value is not None and value is not False:
            ctx.find_root().meta[META + name] = value
        return value

    return callback


def global_options(f: Callable) -> Callable:
    """Attach --db/--json/--actor so they work before or after the sub-command."""
    f = click.option("--actor", metavar="NAME", default=None, expose_value=False, callback=_store("actor"),
                     help="Actor recorded on writes (default: $MIMA_ACTOR or 'owner').")(f)
    f = click.option("--json", "as_json", is_flag=True, default=False, expose_value=False, callback=_store("json"),
                     help="Machine-readable JSON output.")(f)
    f = click.option("--db", metavar="PATH", default=None, expose_value=False, callback=_store("db"),
                     help="Database file (default: $MIMA_DB or the per-user data directory).")(f)
    return f


def _meta(ctx: click.Context, name: str, default: Any = None) -> Any:
    return ctx.find_root().meta.get(META + name, default)


def json_mode(ctx: click.Context | None = None) -> bool:
    ctx = ctx or click.get_current_context()
    return bool(_meta(ctx, "json", False))


def actor(ctx: click.Context | None = None) -> str:
    ctx = ctx or click.get_current_context()
    value = _meta(ctx, "actor") or os.environ.get("MIMA_ACTOR") or "owner"
    value = value.strip()
    if not value:
        raise ValidationError("--actor must not be empty")
    return value


def explicit_actor(ctx: click.Context) -> str | None:
    value = _meta(ctx, "actor") or os.environ.get("MIMA_ACTOR")
    return value.strip() if value and value.strip() else None


def db_path(ctx: click.Context) -> Path:
    return resolve_db_path(_meta(ctx, "db"))


def check_state_paths(ctx: click.Context) -> Path:
    return db_path(ctx)


def get_conn(ctx: click.Context) -> sqlite3.Connection:
    key = META + "_conn"
    root = ctx.find_root()
    if key not in root.meta:
        path = check_state_paths(ctx)
        conn = connect(path)
        root.meta[key] = conn
        root.call_on_close(conn.close)
    return root.meta[key]


# --------------------------------------------------------------------------- output


def _yaml(data: Any) -> str:
    return to_text(data)


def emit(data: dict[str, Any], text: Callable[[dict[str, Any]], None] | None = None) -> None:
    """Print a successful result: JSON object with ok=true, or a human rendering.

    Every string is sanitised for display first (see framing.sanitise_data).
    """
    conn = _meta(click.get_current_context(), "_conn")
    if json_mode():
        click.echo(responses.success(conn, data))
        return
    if warning := getattr(conn, "embedding_warning", None):
        click.echo(warning, err=True)
    data = sanitise_data(data)
    if text is not None:
        text(data)
    else:
        click.echo(_yaml(data))


def echo_framed(text: str) -> None:
    click.echo(frame_text(text))


def emit_error(ctx: click.Context, exc: MimaError) -> None:
    if json_mode(ctx):
        click.echo(responses.failure(_meta(ctx, "_conn"), exc))
    else:
        click.echo(f"error: {sanitise_text(exc.message)}", err=True)
        if exc.details:
            click.echo(_yaml(sanitise_data(exc.details)), err=True)


class MimaGroup(click.Group):
    """Maps Mima errors onto exit codes (and JSON error objects in --json mode)."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except MimaError as exc:
            emit_error(ctx, exc)
            ctx.exit(exc.exit_code)
        except click.UsageError as exc:
            if json_mode(ctx):
                err = MimaError(exc.format_message(), code="usage")
                err.exit_code = 2
                emit_error(ctx, err)
                ctx.exit(2)
            raise
        except BrokenPipeError:
            raise
        except (sqlite3.Error, OSError) as exc:
            emit_error(ctx, responses.storage_error(exc))
            ctx.exit(1)


def read_json_input(source: str | None) -> dict[str, Any]:
    """Load the --input JSON object from a file or '-' (stdin)."""
    if source is None:
        return {}
    try:
        if source == "-":
            text = sys.stdin.read()
        else:
            text = Path(source).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise NotFound(f"--input file not found: {source}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"cannot read --input {source}: {exc}") from None
    if not text.strip():
        raise ValidationError("--input is empty; expected a JSON object")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"--input is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValidationError("--input must be a JSON object")
    return data


def _reject_unknown(data: dict[str, Any], allowed: tuple[str, ...], what: str) -> None:
    unknown = sorted(k for k in data if k not in allowed)
    if unknown:
        raise ValidationError(f"unknown {what} field(s) in --input: {', '.join(unknown)}",
                              details={"allowed": list(allowed)})


def _str_or_none(value: Any, field: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValidationError(f"input field {field!r} must be a string")


def repo_asker(ctx: click.Context) -> projects.Asker | None:
    """A yes/no prompt for linking an unlinked repo, or None when nobody is at a terminal.

    Agents (no terminal) and --json never get a prompt: they get an error saying how to link.
    """
    if json_mode(ctx) or not (sys.stdout.isatty() and sys.stderr.isatty()):
        return None

    def ask(question: str) -> bool:
        try:
            with open("/dev/tty", "w", encoding="utf-8") as out, open("/dev/tty", encoding="utf-8") as inp:
                out.write(f"{question} [Y/n]: ")
                out.flush()
                return inp.readline().strip().lower() in ("", "y", "yes")
        except OSError:
            return False

    return ask


GENERAL_CHOICE = click.Choice([projects.GENERAL])
SCOPE_HELP = "'general' for research that belongs to no project."

RULE_WIDTH = 52


def _rule(label: str = "") -> str:
    """A frame line: `── label ─────…`, RULE_WIDTH wide (or plain `─────…`)."""
    head = f"── {label} " if label else ""
    return head + "─" * max(3, RULE_WIDTH - len(head))


COPY_START = "copy from here ↓"
COPY_END = "to here ↑"
