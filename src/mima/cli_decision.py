"""Decision commands, including CLI-only verification execution."""

import os
import time
from typing import Any

import click

from mima import db as db_mod
from mima import decisions as decisions_mod
from mima import projects, research
from mima import trace as trace_mod
from mima.cli_common import (
    CONTEXT_SETTINGS, MimaGroup, _reject_unknown, _str_or_none, _yaml, actor, echo_framed,
    emit, get_conn, global_options, read_json_input, repo_asker,
)
from mima.errors import NotFound, UsageError
from mima.framing import json_evidence_fields, sanitise_text
from mima.util import require_id


@click.group("decision", cls=MimaGroup, context_settings=CONTEXT_SETTINGS)
@global_options
def decision_group() -> None:
    """Record what was done with the research: add, review, implement, verify."""


REVIEW_KEYS = ("findings", "uncertainties", "citations", "provider", "summary", "tags")


@decision_group.command("review", context_settings=CONTEXT_SETTINGS)
@click.argument("report_id", metavar="REP_ID")
@click.option("--input", "input_src", metavar="FILE|-", help='JSON {"findings": [], "uncertainties": [], "citations": []}.')
@click.option("--finding", multiple=True, metavar="TEXT")
@click.option("--uncertainty", multiple=True, metavar="TEXT")
@click.option("--citation", multiple=True, metavar="TEXT", help="Report heading or cited URL.")
@click.option("--provider", metavar="LABEL", help="Set the provider label.")
@click.option("--summary", metavar="TEXT", help="One sentence stating the conclusion, not the topic (replaces the answer's own).")
@click.option("--tag", "tags", multiple=True, metavar="TAG", help="Tag (repeatable; replaces the answer's own).")
@click.option("--draft", is_flag=True, help="Save a courier draft only while the report is unreviewed.")
@global_options
@click.pass_context
def review(ctx, report_id, input_src, finding, uncertainty, citation, provider, summary, tags, draft):
    """Save a reviewed digest for a report (marks it reviewed)."""
    data = read_json_input(input_src)
    _reject_unknown(data, REVIEW_KEYS, "review")
    conn = get_conn(ctx)
    result = research.review(
        conn,
        report_id,
        findings=research.merge_list_input(data, "findings", finding),
        uncertainties=research.merge_list_input(data, "uncertainties", uncertainty),
        citations=research.merge_list_input(data, "citations", citation),
        provider=provider if provider is not None else _str_or_none(data.get("provider"), "provider"),
        actor=actor(ctx),
        summary=summary if summary is not None else data.get("summary"),
        tags=research.merge_list_input(data, "tags", tags),
        draft=draft,
    )
    emit(result, lambda r: click.echo(
        f"reviewed {r['report_id']}: {len(r['digest']['findings'])} finding(s), "
        f"{len(r['digest']['uncertainties'])} uncertainty(ies), {len(r['digest']['citations'])} citation(s)"))


DECIDE_KEYS = ("project", "choice", "rationale", "rules_out", "reports", "supersedes")


@decision_group.command("add", context_settings=CONTEXT_SETTINGS)
@click.option("--project", metavar="SLUG")
@click.option("--input", "input_src", metavar="FILE|-",
              help='JSON {"choice", "rationale", "rules_out", "reports": [], "supersedes"}.')
@click.option("--choice", metavar="TEXT")
@click.option("--rationale", metavar="TEXT")
@click.option("--rules-out", metavar="TEXT", help="Optional: what approach is rejected or constrained.")
@click.option("--report", "reports", multiple=True, metavar="REP_ID")
@click.option("--supersedes", metavar="DEC_ID")
@global_options
@click.pass_context
def decide(ctx, project, input_src, choice, rationale, rules_out, reports, supersedes):
    """Record a project decision with its evidence."""
    data = read_json_input(input_src)
    _reject_unknown(data, DECIDE_KEYS, "decision")
    in_project = _str_or_none(data.get("project"), "project")
    if project and in_project and project != in_project:
        raise UsageError(f"--project {project!r} conflicts with input project {in_project!r}")
    project = project or in_project
    conn = get_conn(ctx)
    if not project:
        project = projects.resolve_view(conn, project=None, ask=repo_asker(ctx))
    if not project:
        raise UsageError("a decision belongs to a project: run this inside a linked repo or pass --project <slug>")
    result = decisions_mod.decide(
        conn,
        project=project,
        choice=choice if choice is not None else data.get("choice"),
        rationale=rationale if rationale is not None else data.get("rationale"),
        rules_out=rules_out if rules_out is not None else _str_or_none(data.get("rules_out"), "rules_out"),
        reports=research.merge_list_input(data, "reports", reports),
        supersedes=supersedes if supersedes is not None else _str_or_none(data.get("supersedes"), "supersedes"),
        actor=actor(ctx),
    )
    emit(result, lambda r: click.echo(_yaml(r)))


@decision_group.command("implement", context_settings=CONTEXT_SETTINGS)
@click.option("--decision", required=True, metavar="DEC_ID")
@click.option("--repo", required=True, metavar="REPO")
@click.option("--ref", "change_ref", required=True, metavar="REF", help="Commit SHA, branch or PR.")
@click.option("--verify-cmd", metavar="CMD", help="Pre-agreed shell command for `decision verify --run-saved`.")
@click.option("--notes", metavar="TEXT")
@global_options
@click.pass_context
def implement(ctx, decision, repo, change_ref, verify_cmd, notes):
    """Attach an implementation (repo + ref) to a decision."""
    conn = get_conn(ctx)
    emit(decisions_mod.implement(conn, decision=decision, repo=repo, ref=change_ref,
                                 verify_cmd=verify_cmd, notes=notes, actor=actor(ctx)))


def _passive_git_state() -> tuple[str | None, bool | None, int | None]:
    import subprocess

    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=3)
        if head.returncode != 0:
            return None, None, None
        tracked = subprocess.run(["git", "status", "--porcelain", "-uno"], capture_output=True, text=True, timeout=3)
        all_st = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, timeout=3)
        dirty = bool(tracked.stdout.strip()) if tracked.returncode == 0 else None
        untracked = (
            sum(1 for ln in all_st.stdout.splitlines() if ln.startswith("?? "))
            if all_st.returncode == 0
            else None
        )
        return head.stdout.strip() or None, dirty, untracked
    except (OSError, subprocess.SubprocessError):
        return None, None, None


VERIFY_TIMEOUT_S = 600


def _run_verification_cmd(cmd: str) -> tuple[str, dict[str, Any]]:
    import signal
    import subprocess

    t0 = time.monotonic()
    with subprocess.Popen(cmd, shell=True, start_new_session=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        try:
            stdout, stderr = proc.communicate(timeout=VERIFY_TIMEOUT_S)
            exit_code = proc.returncode
            combined = (stdout + ("\n" if stdout and stderr else "") + stderr).strip()
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            exit_code = 124
            combined = f"timed out after {exc.timeout}s"
    duration_ms = round((time.monotonic() - t0) * 1000)
    git_head, git_dirty, git_untracked = _passive_git_state()
    tail = sanitise_text(combined[-3000:], comments=True) if combined else ""
    proof: dict[str, Any] = {
        "command": cmd,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "output_tail": tail,
    }
    if git_head is not None:
        proof["git_head"] = git_head
        if git_dirty is not None:
            proof["git_dirty"] = git_dirty
        if git_untracked:
            proof["git_untracked"] = git_untracked
    return ("pass" if exit_code == 0 else "fail"), proof


@decision_group.command("verify", context_settings=CONTEXT_SETTINGS)
@click.option("--implementation", required=True, metavar="IMP_ID")
@click.option("--status", type=click.Choice(list(decisions_mod.VERIFY_STATUSES)))
@click.option("--run", "run_cmd", metavar="CMD", help="CLI-only: run CMD and record pass/fail + proof.")
@click.option("--run-saved", is_flag=True, help="CLI-only: run the pre-committed --verify-cmd on this implementation.")
@click.option("--notes", metavar="TEXT")
@global_options
@click.pass_context
def verify(ctx, implementation, status, run_cmd, run_saved, notes):
    """Record a verification outcome for exactly one implementation."""
    if sum((status is not None, run_cmd is not None, run_saved)) != 1:
        raise UsageError("pass exactly one of --status, --run CMD, or --run-saved")
    conn = get_conn(ctx)
    who = actor(ctx)
    proof = None
    if run_saved or run_cmd is not None:
        imp_id = require_id(implementation, "imp", "implementation")
        row = conn.execute("SELECT verify_cmd FROM implementations WHERE id = ?", (imp_id,)).fetchone()
        if row is None:
            raise NotFound(f"implementation not found: {imp_id}")
        if run_saved:
            run_cmd = row["verify_cmd"]
            if not run_cmd:
                raise UsageError(f"implementation {imp_id} has no saved --verify-cmd; pass --run CMD or --status")
        if not run_cmd.strip() or "\x00" in run_cmd:
            raise UsageError("verification command must be nonblank and contain no NUL bytes")
        # Check writability before allowing command side effects, without
        # holding a writer lock for the duration of a potentially long test.
        with db_mod.write_tx(conn):
            pass
        status, proof = _run_verification_cmd(run_cmd)
    result = decisions_mod.verify(conn, implementation=implementation, status=status, notes=notes,
                                  proof=proof, actor=who)
    if proof:
        result.update(json_evidence_fields())
    emit(result, (lambda r: echo_framed(_yaml(r))) if proof else None)


@decision_group.command("trace", context_settings=CONTEXT_SETTINGS)
@click.argument("decision_id", required=False, metavar="DEC_ID")
@click.option("--project", metavar="SLUG", help="Only this project (default: this repo's).")
@click.option("--format", "fmt", type=click.Choice(["text", "mermaid"]), default="text", show_default=True,
              help="Output format when not using --json.")
@global_options
@click.pass_context
def trace_cmd(ctx, decision_id, project, fmt):
    """Visualize decision chains (request -> report -> decision -> implementation -> verification)."""
    conn = get_conn(ctx)
    if decision_id is None:
        project = projects.resolve_view(conn, project=project, ask=repo_asker(ctx))
    elif project is not None:
        raise UsageError("pass either DEC_ID or --project, not both")
    result = trace_mod.build_trace(conn, decision_id=decision_id, project=project)
    if fmt == "mermaid":
        result["mermaid"] = trace_mod.render_mermaid(result)

    def text_out(r):
        click.echo(r["mermaid"] if fmt == "mermaid" else trace_mod.render_text(r))

    emit(result, text_out)
