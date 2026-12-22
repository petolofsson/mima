"""Research requests, imports and clipboard capture."""

import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import click

from mima import clipboard, listener, markers, projects, research
from mima import ingest as ingest_mod
from mima.cli_common import (
    CONTEXT_SETTINGS, COPY_END, COPY_START, GENERAL_CHOICE, RULE_WIDTH, SCOPE_HELP,
    _rule, actor, db_path, echo_framed, emit, get_conn, global_options, json_mode, repo_asker,
)
from mima.errors import MimaError, ConfirmationRequired, NotFound, UsageError, ValidationError
from mima.framing import json_evidence_fields, sanitise_text
from mima.util import require_id


# --------------------------------------------------------------------------- ask


def _copy_to_clipboard(text: str) -> str | None:
    return clipboard.copy(text)


def _paste_from_clipboard() -> tuple[str | None, bytes | None]:
    return clipboard.paste()


def _poll_clipboard() -> tuple[str | None, bytes | None]:
    """One read for `mima wait`, with only the tools safe to run once a second."""
    return clipboard.paste(polling=True)


def _start_listener(ctx: click.Context) -> bool:
    """Start the clipboard listener for this library (replaced in tests)."""
    return listener.start(db_path(ctx), actor(ctx))


def _check_can_poll() -> None:
    """The first read failed: refuse, saying why, unless the clipboard is just empty or not text."""
    installed = clipboard.installed_poll_tools()
    if not installed:
        if clipboard.is_gnome_wayland():
            raise UsageError("on GNOME Wayland `mima wait` needs xclip or xsel (wl-paste would take focus "
                             "every second): install xclip, or copy the answer and run `mima import`")
        raise UsageError(f"no clipboard tool is installed (tried {clipboard.PASTE_NAMES}): install "
                         "wl-clipboard or xclip, or copy the answer and run `mima import`")
    if not clipboard.desktop_reachable():
        raise UsageError(f"{' and '.join(installed)} could not reach your desktop session from here. In tmux, "
                         "herdr or SSH, open a fresh session started from your current login; or copy the "
                         "answer and run `mima import`")


def _rule_with_status(status: str, colour: str) -> None:
    """The closing frame line, `── to here ↑ · <status> ──…`, with the status coloured, on stderr."""
    lead = f"── {COPY_END} · "
    click.secho(lead, fg="bright_black", nl=False, err=True)
    click.secho(status, fg=colour, bold=True, nl=False, err=True)
    click.secho(" " + "─" * max(3, RULE_WIDTH - len(lead) - len(status) - 1), fg="bright_black", err=True)


ASK_SOURCES = 'mima ask "<question>", mima ask --prompt-file <file>, or pipe it in: ... | mima ask'


def _stdout_is_terminal() -> bool:
    return sys.stdout.isatty() and sys.stderr.isatty()


def _stdin_is_terminal() -> bool:
    return sys.stdin.isatty()


@click.command(context_settings=CONTEXT_SETTINGS)
@click.argument("text", required=False, metavar='["QUESTION"]')
@click.option("--project", metavar="SLUG", help="Project the request belongs to (default: this repo's).")
@click.option("--scope", type=GENERAL_CHOICE, help=SCOPE_HELP)
@click.option("--prompt-file", type=click.Path(dir_okay=False, path_type=Path), help="File containing the prompt.")
@click.option("--input", "input_src", metavar="FILE|-", help="Read the prompt text from a file or '-' (stdin).")
@click.option("--question", metavar="TEXT", help="Short question/title (default: first line of the prompt).")
@click.option("--copy/--no-copy", default=None,
              help="Copy the paste-ready prompt to the clipboard (default: on in a terminal, off with --json).")
@global_options
@click.pass_context
def ask(ctx, text, project, scope, prompt_file, input_src, question, copy):
    """Register a research request and print the paste-ready prompt with its marker footer.

    Give the prompt as text (mima ask "Which queue should we use?"), with --prompt-file,
    with --input FILE|-, or piped in. In a terminal the prompt is also copied to the clipboard.
    """
    sources = [s for s in (text, prompt_file, input_src) if s is not None]
    if len(sources) > 1:
        raise UsageError(f"give the prompt only one way: {ASK_SOURCES}")
    if prompt_file is not None:
        try:
            text = prompt_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise NotFound(f"prompt file not found: {prompt_file}") from None
        except (OSError, UnicodeDecodeError) as exc:
            raise ValidationError(f"cannot read prompt file {prompt_file}: {exc}") from None
    elif input_src is not None:
        try:
            text = (sys.stdin.read() if input_src == "-"
                    else Path(input_src).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise NotFound(f"--input file not found: {input_src}") from None
        except (OSError, UnicodeDecodeError) as exc:
            raise ValidationError(f"cannot read --input {input_src}: {exc}") from None
    elif text is None and not sys.stdin.isatty():
        text = sys.stdin.read()
    if text is None or not text.strip():
        raise UsageError(f"no prompt given. Use {ASK_SOURCES}")
    if copy is None:
        copy = not json_mode(ctx) and _stdout_is_terminal()
    conn = get_conn(ctx)
    scope_type, slug = projects.resolve_target(conn, project=project, scope=scope, ask=repo_asker(ctx))
    result = research.ask(conn, scope_type=scope_type, project_slug=slug, prompt_text=text,
                          question=question, actor=actor(ctx))
    result["listening"] = _start_listener(ctx)
    if copy:
        tool = _copy_to_clipboard(result["paste_ready_prompt"])
        result["copied"] = tool is not None
        result["copy_tool"] = tool
        if tool is None:
            result["warnings"] = [f"no clipboard tool found (tried {clipboard.COPY_NAMES}); copy the prompt manually"]

    def text_out(r):
        # stdout holds only the prompt, byte for byte what is copied. In a terminal the parts meant
        # for the AI (instruction, markers) are dark grey so the question stands out; colour is
        # dropped when stdout is not a terminal. The frame lines go to stderr.
        scope = r["scope"].removeprefix("project:")
        if r["researched_before"]:
            click.secho("Researched before (check these first):", fg="yellow", bold=True, err=True)
            for h in r["researched_before"]:
                click.secho(f"  {h['id']}  {h['date'][:10]}  {h['title_or_question']}", fg="yellow", err=True)
                if h.get("summary"):
                    click.secho(f"    {h['summary']}", fg="yellow", err=True)
        click.secho(_rule(f"Mima · {scope} · {COPY_START}"), fg="bright_black", err=True)
        prompt = r["paste_ready_prompt"]
        head = research.HEADER_TEMPLATE.format(req_id=r["request_id"])
        foot = research.prompt_footer(r["request_id"], r["reuse_tags"])
        if prompt.startswith(head) and prompt.endswith(foot) and len(prompt) > len(head) + len(foot):
            click.secho(head, fg="bright_black", nl=False)
            click.echo(prompt[len(head):-len(foot)], nl=False)
            click.secho(foot, fg="bright_black", nl=False)
        else:
            click.echo(prompt, nl=False)
        if not copy:
            click.secho(_rule(COPY_END), fg="bright_black", err=True)
        elif r["copied"]:
            _rule_with_status("✓ copied to clipboard", "green")
        else:
            _rule_with_status(f"⚠ not copied: {r['warnings'][0]}", "yellow")
        if r["listening"]:
            click.secho("Copy the AI's whole reply to import it automatically.",
                        fg="bright_black", err=True)

    emit(result, text_out)


# --------------------------------------------------------------------------- import


def _confirm_on_tty(question: str) -> bool:
    """Ask on the controlling terminal; used when stdin is the piped report. Refuses if there is none."""
    try:
        # Separate read and write handles: a terminal is not seekable, so "r+" fails.
        with open("/dev/tty", "w", encoding="utf-8") as out, open("/dev/tty", encoding="utf-8") as inp:
            out.write(f"{question} [y/N]: ")
            out.flush()
            return inp.readline().strip().lower() in ("y", "yes")
    except OSError:
        raise ConfirmationRequired("no terminal to confirm on: re-run with --yes") from None


@click.command("import", context_settings=CONTEXT_SETTINGS)
@click.argument("file", required=False, type=click.Path(dir_okay=False, allow_dash=True, path_type=Path))
@click.option("--request", "request_id", metavar="REQ_ID", help="Link to this request (default: the one its Mima-Request line names).")
@click.option("--latest", is_flag=True, help="Link to the most recently asked request.")
@click.option("--project", metavar="SLUG", help="Standalone report for a project (no prior `mima ask`).")
@click.option("--scope", type=GENERAL_CHOICE, help="Standalone report in the general scope.")
@click.option("--provider", metavar="LABEL", help="Provider label (never guessed).")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@global_options
@click.pass_context
def import_cmd(ctx, file, request_id, latest, project, scope, provider, yes):
    """Import a browser AI's answer (a file is never modified).

    With no FILE the answer is read from the clipboard; FILE may also be - for stdin.
    An answer that keeps its Mima-Request line goes to that request without a question.
    Without one it goes to --request or --latest, or to the only request still waiting for an
    answer (after you confirm); otherwise it is a standalone report for this repo's project (or general).
    """
    conn = get_conn(ctx)
    source = "file"
    data = None
    if file is None:
        source = "clipboard"
        tool, data = _paste_from_clipboard()
        if tool is None and not json_mode(ctx) and _stdin_is_terminal():
            # No clipboard tool installed: paste into the terminal instead (needs nothing extra).
            source = "terminal"
            click.echo(f"No clipboard tool found (tried {clipboard.PASTE_NAMES}).", err=True)
            click.echo("Paste the answer here, then press Ctrl-D on an empty line:", err=True)
            data = sys.stdin.buffer.read(ingest_mod.MAX_REPORT_BYTES + 1)
        elif tool is None:
            raise UsageError(f"no clipboard tool found (tried {clipboard.PASTE_NAMES}): "
                             "give a FILE, or - to read the answer from stdin")
        if len(data) > ingest_mod.MAX_REPORT_BYTES:
            data = data[: ingest_mod.MAX_REPORT_BYTES + 1]
        if not data.strip():
            raise ValidationError("nothing to import: the clipboard is empty (copy the AI's answer first)"
                                  if source == "clipboard" else "nothing to import: nothing was pasted")
    elif str(file) == "-":
        source = "stdin"
        data = sys.stdin.buffer.read(ingest_mod.MAX_REPORT_BYTES + 1)
    path = file if source == "file" else None
    by_marker = waiting_match = False
    explicit = bool(request_id or latest or project or scope)
    if not explicit:
        request_id = ingest_mod.marked_request(path, data)
        by_marker = request_id is not None
    if not (request_id or latest):
        scope_type, project = projects.resolve_target(conn, project=project, scope=scope, ask=repo_asker(ctx))
        scope = projects.GENERAL if scope_type != "project" else None
        if not explicit:
            waiting = ingest_mod.waiting_requests(conn, project_slug=project)
            if len(waiting) == 1:
                request_id, project, scope, waiting_match = waiting[0], None, None, True
    plan = ingest_mod.plan_manual_import(conn, path, request_id=request_id,
                                         project=project, general=projects.is_general(scope), latest=latest,
                                         data=data, source=source)
    target = {
        "request_id": plan.get("request_id"),
        "scope": projects.scope_label(plan["scope_type"], plan.get("project_slug")),
        "project_slug": plan.get("project_slug"),
        "question": plan.get("question"),
        "file": plan["file"],
        "bytes": plan["bytes"],
        "sha256": plan["sha256"],
        **json_evidence_fields(),
        "starts": plan["first_line"],
        "has_marker": plan["has_marker"],
        "looks_cut_off": plan["looks_cut_off"],
        "matched_by": "marker" if by_marker else "only_waiting_request" if waiting_match else "option",
    }

    def show_preview():
        click.echo(sanitise_text(f"Target: {ingest_mod.describe_target(plan)}"))
        click.echo(sanitise_text(f"File:   {plan['file']} ({plan['bytes']} bytes)"))
        echo_framed(f'Starts: "{plan["first_line"]}"')
        if plan["has_marker"]:
            click.echo("Marker: yes, matches this request")
        elif waiting_match:
            click.echo("Marker: none; this is the only request still waiting for an answer")
        elif plan.get("request_id"):
            click.echo("Marker: WARNING: no Mima-Request line in this text. Is this really the answer? "
                       "(Did you copy something else since?)")
        if plan["looks_cut_off"]:
            click.echo("WARNING: the answer may be cut off: it has its Mima-Request-Start line but no "
                       "Mima-Request-End line or summary. Check you copied all of it.", err=True)

    # The marker naming the request is the confirmation; anything else is asked about.
    if not yes and not (by_marker and plan["has_marker"]):
        if json_mode(ctx):
            raise ConfirmationRequired("import needs confirmation: re-run with --yes", details={"target": target})
        show_preview()
        if source in ("stdin", "terminal"):
            ok = _confirm_on_tty("Import into this target?")
        else:
            try:
                ok = click.confirm("Import into this target?", default=False)
            except click.Abort:
                ok = False
        if not ok:
            raise ConfirmationRequired("import not confirmed; nothing was imported", details={"target": target})
    elif not json_mode(ctx):
        show_preview()
    result = ingest_mod.execute_manual_import(conn, plan, actor=actor(ctx), provider=provider)
    out = {**result, "target": target, **json_evidence_fields()}

    def text_out(r):
        if r["status"] == "duplicate":
            click.echo(f"duplicate: identical bytes already stored as {r['report_id']}")
        else:
            click.echo(f"{r['status']}: {r['report_id']}")
        if r.get("earlier_reports"):
            click.echo(f"note: {r['request_id']} already had an answer ({', '.join(r['earlier_reports'])}); "
                       "both are kept", err=True)

    emit(out, text_out)


WAIT_TIMEOUT_S = 1800
WAIT_INTERVAL_S = 1.0
_sleep = time.sleep  # replaced in tests
_clock = time.monotonic


def _answer_for(conn: sqlite3.Connection, request_ids: list[str]) -> sqlite3.Row | None:
    """A report already stored for one of these requests (e.g. imported by hand meanwhile)."""
    marks = ",".join("?" * len(request_ids))
    return conn.execute(f"SELECT id, request_id, raw_bytes FROM reports WHERE request_id IN ({marks}) "
                        "ORDER BY imported_at DESC, rowid DESC LIMIT 1", request_ids).fetchone()


def _import_copied_answer(conn: sqlite3.Connection, wanted: list[str], last_sha: str | None,
                          who: str, *, check_poll: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    """Read the clipboard once; import it if it is the answer to one of `wanted`.

    Returns (import result or None, digest of what was read). Only the digest of a copy is kept,
    never its text; the prompt itself, conflicting markers or an oversized copy are skipped.
    """
    tool, data = _poll_clipboard()
    if check_poll and tool is None:
        _check_can_poll()
    sha = None if data is None else ingest_mod.sha256_hex(data)
    if not data or sha == last_sha:
        return None, last_sha
    rid = ingest_mod.marked_request(None, data[: ingest_mod.MAX_REPORT_BYTES + 1])
    if rid not in wanted:
        return None, sha
    try:
        plan = ingest_mod.plan_manual_import(conn, None, request_id=rid, project=None, general=False,
                                             data=data, source="clipboard")
    except MimaError:
        return None, sha
    result = ingest_mod.execute_manual_import(conn, plan, actor=who, provider=None)
    return {**result, "looks_cut_off": plan["looks_cut_off"]}, sha


@click.command("listen", hidden=True, context_settings=CONTEXT_SETTINGS)
@global_options
@click.pass_context
def listen_cmd(ctx):
    """Import copied answers for every project until no recent request is waiting (started by `ask`)."""
    lock = listener.acquire(db_path(ctx))
    if lock is None:
        emit({"status": "already_running", "imported": []})
        return
    conn = get_conn(ctx)
    last_sha, imported = None, []
    try:
        while not listener.stop_requested(lock):
            try:
                wanted = ingest_mod.recent_waiting_requests(conn, max_age_s=listener.LISTEN_WINDOW_S)
                if not wanted:
                    break
                out, last_sha = _import_copied_answer(conn, wanted, last_sha, actor(ctx))
            except sqlite3.OperationalError:  # the library is busy for a moment: try again next poll
                out = None
            if out is not None:
                imported.append(out["report_id"])
            _sleep(WAIT_INTERVAL_S)
    finally:
        lock.close()
    emit({"status": "idle", "imported": imported})


@click.command("wait", context_settings=CONTEXT_SETTINGS)
@click.argument("request_id", required=False, metavar="[REQ_ID]")
@click.option("--timeout", type=click.IntRange(min=1), default=WAIT_TIMEOUT_S, show_default=True,
              help="Give up after this many seconds.")
@global_options
@click.pass_context
def wait_cmd(ctx, request_id, timeout):
    """Wait for the answer to be copied, then import it (run it in the background after `mima ask`).

    Watches the clipboard about once a second. Imports the first copied text whose Mima-Request
    line names REQ_ID (default: any request of this repo's project still waiting for an answer) and
    that is not just the prompt. Everything else copied meanwhile is ignored and not kept.
    """
    conn = get_conn(ctx)
    if request_id:
        request_id = require_id(request_id, "req", "request")
        if conn.execute("SELECT 1 FROM requests WHERE id = ?", (request_id,)).fetchone() is None:
            raise NotFound(f"request not found: {request_id}")
        wanted = [request_id]
    else:
        _, project = projects.resolve_target(conn, project=None, scope=None, ask=repo_asker(ctx))
        wanted = ingest_mod.waiting_requests(conn, project_slug=project)
        if not wanted:
            raise NotFound("no request is waiting for an answer here: run `mima ask` first")
    # A listener started by `mima ask` already imports the answer: then only watch the library.
    listening = listener.is_running(db_path(ctx))
    if sys.platform == "darwin" and not listening:
        click.echo("If macOS asks whether your terminal may paste from other apps, choose Allow (or set it "
                   "under Privacy & Security > Paste from Other Apps), or copy the answer and run "
                   "`mima import`.", err=True)
    if not json_mode(ctx):
        click.echo(f"Waiting up to {timeout // 60 or 1} min for the answer to {', '.join(wanted)}: "
                   "copy the AI's whole reply (Ctrl-C to stop).", err=True)
    start, last_sha = _clock(), None
    while True:
        out = None
        done = _answer_for(conn, wanted)
        if done is not None:
            out = {"status": "already_imported", "report_id": done["id"], "request_id": done["request_id"],
                   "looks_cut_off": markers.looks_cut_off(markers.find_marker(done["raw_bytes"]),
                                                          markers.decode(done["raw_bytes"]))}
        elif not listener.is_running(db_path(ctx)):  # checked each time: a listener may stop or start
            out, last_sha = _import_copied_answer(conn, wanted, last_sha, actor(ctx), check_poll=True)
        if out is not None:
            break
        if _clock() - start >= timeout:
            raise NotFound(f"no answer was copied within {timeout} seconds; nothing was imported. Copy the "
                           "AI's reply and run `mima import`, or run `mima wait` again", code="timeout")
        _sleep(WAIT_INTERVAL_S)
    q = conn.execute("SELECT question FROM requests WHERE id = ?", (out["request_id"],)).fetchone()
    out.update(question=q["question"] if q else None, waited_seconds=round(_clock() - start),
               next_command=f"mima read {out['report_id']} --json")

    def text_out(r):
        click.echo(f"{r['status']}: {r['report_id']} (answer to {r['request_id']})")
        if r["looks_cut_off"]:
            click.echo("WARNING: the answer may be cut off: it has its Mima-Request-Start line but no "
                       "Mima-Request-End line or summary. Check you copied all of it.", err=True)

    emit(out, text_out)
