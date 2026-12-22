"""Read-only CLI commands and human-readable evidence displays."""

import json
import math
import sys

import click

from mima import lookup, projects, research, views
from mima.cli_common import (
    CONTEXT_SETTINGS, COPY_END, COPY_START, GENERAL_CHOICE, _meta, _rule, _store, _yaml,
    echo_framed, emit, get_conn, global_options, json_mode, repo_asker,
)
from mima.errors import UsageError
from mima.framing import (
    EVIDENCE_NOTICE, TRUST_UNTRUSTED, delimiters, json_evidence_fields, new_token, sanitise_data,
)
from mima.query import SCOPES, TYPE_FILTERS


@click.command("next", context_settings=CONTEXT_SETTINGS)
@click.option("--compact", is_flag=True, expose_value=False, callback=_store("compact"),
              help="Show project counts, warnings and next action without the full lists.")
@click.option("--project", metavar="SLUG", help="Only this project (default: this repo's).")
@click.option("--scope", type=GENERAL_CHOICE, help="Only the general scope's work.")
@global_options
@click.pass_context
def next_cmd(ctx, project, scope):
    """What is waiting (unreviewed answers, open requests) and the next step to take (read-only).

    Inside a repo: its project. Outside a repo: every scope.
    """
    conn = get_conn(ctx)
    general = projects.is_general(scope)
    explicit = project
    if not general:
        project = projects.resolve_view(conn, project=project, ask=repo_asker(ctx))
    res = research.next_action(conn, project=project, general=general,
                               project_from_repo=bool(project) and not explicit)
    res["unreviewed"] = research.inbox(conn, project=project, general=general)
    res.update(json_evidence_fields())
    if _meta(ctx, "compact"):
        res = views.overview(res)

    def text_out(r):
        n = r["next"]
        click.echo(f"Next: {n['action'].replace('_', ' ')}" + (f" {n['id']}" if n["id"] else ""))
        if "title" in n:
            click.echo(f"  {n['title']}")
        click.echo(f"  why: {n['why']}")
        if "commands" in n:
            click.echo("Run:")
            for c in n["commands"]:
                click.echo(f"  {c}")
        c = r["counts"]
        click.echo(f"({r['scope']}: {c['unreviewed_reports']} unreviewed report(s), "
                   f"{c['unverified_implementations']} unverified implementation(s), "
                   f"{c['unimplemented_decisions']} unimplemented decision(s), "
                   f"{c['awaiting_requests']} request(s) awaiting an answer)")
        warnings = r.get("warnings", {})
        if provider := r.get("embedding_provider"):
            click.echo(f"Saved embedding provider: {provider}")
        if citation := warnings.get("unreviewed_citations"):
            click.echo(f"{citation['count']} unreviewed citation(s) in active decisions "
                       f"(example {citation['decision_id']} cites {citation['report_id']})")
        if coverage := warnings.get("partial_decision_vectors"):
            click.echo(f"Partial semantic coverage for active decisions "
                       f"({coverage['stored']}/{coverage['total']} vectors across {coverage['models']} model(s))")
        if "alerts" in r:
            click.echo(f"Active decisions: {r['active_decisions']}")
            if r.get("search_terms"):
                click.echo("Search terms: " + ", ".join(r["search_terms"]))
            if r.get("lookup_hint"):
                click.echo(r["lookup_hint"])
            for kind, alert in r["alerts"].items():
                click.echo(f"  {kind.replace('_', ' ')}: {alert['count']} (example {alert['example_id']})")
            return
        if r["unreviewed"]:
            click.echo("Unreviewed answers:")
            for it in r["unreviewed"]:
                click.echo(f"  {it['id']}  {it['scope']}  {it['imported_at']}  {it['title_or_question']}")
                _echo_meta(it, indent="    ")
        if r["decisions"]:
            click.echo("Recorded decisions (`mima read <dec_id>` for rationale and evidence):")
            for d in r["decisions"]:
                click.echo(f"  {d['id']}  [{d['status']}, verification: {d['verification_status']}]  {d['choice']}")
        if r.get("aging"):
            click.echo("Aging / unresolved:")
            for a in r["aging"]:
                click.echo(f"  {a['id']}  [{a['hint']}]  {a['title']}")

    emit(res, text_out)


def _parse_since_hours(spec: str) -> float:
    raw = (spec or "").strip().lower()
    if not raw:
        raise UsageError("--since must not be empty (e.g. 4h, 30m, 1d)")
    mult = 1.0
    if raw.endswith("h"):
        raw = raw[:-1]
    elif raw.endswith("m"):
        raw, mult = raw[:-1], 1.0 / 60.0
    elif raw.endswith("d"):
        raw, mult = raw[:-1], 24.0
    try:
        val = float(raw) * mult
    except ValueError:
        raise UsageError(f"invalid --since {spec!r}; use e.g. 4h, 30m, or 1d") from None
    if not math.isfinite(val) or val <= 0:
        raise UsageError("--since must be finite and positive")
    return val


@click.command("pending", context_settings=CONTEXT_SETTINGS)
@click.option("--since", default="4h", show_default=True, metavar="DURATION",
              help="Only items created within this window (e.g. 4h, 30m, 1d).")
@click.option("--project", metavar="SLUG", help="Only this project (default: this repo's).")
@click.option("--scope", type=GENERAL_CHOICE, help="Only the general scope's work.")
@global_options
@click.pass_context
def pending_cmd(ctx, since, project, scope):
    """Session-scoped unresolved items (for non-blocking Stop / SessionEnd hooks)."""
    conn = get_conn(ctx)
    general = projects.is_general(scope)
    if not general:
        project = projects.resolve_view(conn, project=project, ask=repo_asker(ctx))
    res = research.pending_since(conn, since_hours=_parse_since_hours(since), project=project, general=general)
    if any(item["kind"] == "unreviewed_report" for item in res["items"]):
        res.update(json_evidence_fields())

    def text_out(r):
        if not r["items"]:
            click.echo(f"nothing pending in the last {since} ({r['scope']})")
            return
        click.echo(f"{r['count']} pending item(s) in the last {since} ({r['scope']}):")
        for it in r["items"]:
            show = echo_framed if it["kind"] == "unreviewed_report" else click.echo
            show(f"  {it['kind']}  {it['id']}  {it['title']}")

    emit(res, text_out)


@click.command(context_settings=CONTEXT_SETTINGS)
@click.argument("ref", metavar="ID")
@click.option("--raw", is_flag=True,
              help="Exact stored bytes, whole (JSON: raw_base64; text: unaltered bytes inside the delimiters).")
@click.option("--offset", type=int, default=0, show_default=True,
              help="Reports: start the page at this character (use next_offset from the page before).")
@click.option("--outline", "outline_only", is_flag=True,
              help="Reports: show only metadata and the heading outline (no body content).")
@click.option("--section", metavar="HEADING",
              help="Reports: read only the section whose Markdown heading matches HEADING.")
@global_options
@click.pass_context
def read(ctx, ref, raw, offset, outline_only, section):
    """Read a request, report, decision (with implementations and verifications), implementation or verification.

    A long report comes in pages of about 10,000 characters: run next_command (or --offset
    <next_offset>) for the next page, or use --outline / --section to read a single heading.
    """
    conn = get_conn(ctx)
    record = research.read_any(conn, ref, raw=raw, offset=offset, outline_only=outline_only, section=section)
    if json_mode(ctx):
        emit(record)
        return
    record = sanitise_data(record)  # display copy; --raw below still prints the exact stored bytes
    if record.get("kind") == "report":
        meta = {k: v for k, v in record.items() if k not in ("content", "raw_base64", "evidence_notice")}
        click.echo(_yaml(meta))
        click.echo(f"evidence_notice: {EVIDENCE_NOTICE}")
        if raw:
            sys.stdout.flush()
            out = sys.stdout.buffer
            import base64

            data = base64.b64decode(record["raw_base64"])
            begin, end = delimiters(new_token(data))
            out.write(begin.encode() + b"\n")
            out.write(data)
            if not data.endswith(b"\n"):
                out.write(b"\n")
            out.write(end.encode() + b"\n")
            out.flush()
        elif outline_only:
            return
        else:
            echo_framed(record["content"])
            if record["next_offset"] is not None:
                click.echo(f"More: characters {record['offset']}-{record['next_offset']} of "
                           f"{record['content_chars']} shown; run `mima read {record['id']} "
                           f"--offset {record['next_offset']}` for the next page.")
        return
    if record.get("trust") == TRUST_UNTRUSTED:
        click.echo(f"evidence_notice: {EVIDENCE_NOTICE}")
        echo_framed(_yaml(record))
        return
    if record.get("kind") == "request" and record.get("paste_ready_prompt"):
        prompt = record.pop("paste_ready_prompt")
        record.pop("prompt_text", None)  # the paste-ready prompt below contains it
        click.echo(_yaml(record))
        click.echo(_rule(f"prompt to paste · {COPY_START}"))
        click.echo(prompt, nl=False)
        click.echo(_rule(COPY_END))
        return
    click.echo(_yaml(record))


def _echo_meta(it: dict, indent: str = "  ") -> None:
    """A report's one-line summary and tags (the answer's own unless a review replaced them)."""
    if it.get("summary"):
        click.echo(f"{indent}summary: {it['summary']}")
    if it.get("tags"):
        click.echo(f"{indent}tags: {', '.join(it['tags'])}")


@click.command(context_settings=CONTEXT_SETTINGS)
@click.argument("query", required=False)
@click.option("--compact", is_flag=True, expose_value=False, callback=_store("compact"),
              help="Preview ranked hits. Use mima read for full decision reasoning.")
@click.option("--choices", is_flag=True, expose_value=False, callback=_store("choices"),
              help="List one project's active decision choices, with up to three excerpts.")
@click.option("--project", metavar="SLUG", help="Only this project's records (default: this repo's).")
@click.option("--scope", type=click.Choice(list(SCOPES)),
              help="Restrict to one scope ('all' searches everything, even inside a repo).")
@click.option("--type", "types", multiple=True, type=click.Choice(list(TYPE_FILTERS)), help="Item type (repeatable).")
@click.option("--tag", "tags", multiple=True, metavar="TAG", help="Require this tag (repeatable).")
@click.option("--include-superseded/--active-only", default=True, show_default=True,
              help="Include superseded decisions (labelled 'superseded').")
@click.option("--limit", default=10, show_default=True, type=int)
@global_options
@click.pass_context
def search(ctx, query, project, scope, types, tags, include_superseded, limit):
    """Ranked full-text search with separate pointers to matching original report text."""
    choices = _meta(ctx, "choices")
    result = lookup.search(get_conn(ctx), query, project=project, scope=scope, types=types, tags=tags,
                           include_superseded=include_superseded, limit=limit, choices=choices,
                           compact=_meta(ctx, "compact"), ask=repo_asker(ctx))
    emit(result, _show_choices if choices else _show_search)


def _show_search(r):
    if not r["items"] and not r.get("source_matches") and not r.get("decision_matches"):
        click.echo("no results")
        return
    for i, it in enumerate(r["items"], 1):
        label = f" [{it['label']}]" if it.get("label") else ""
        click.echo(f"{i}. {it['item_type']}{label}  {it['id']}  {it['scope']}  {it['date']}")
        if "title_or_question" in it:
            click.echo(f"   {it['title_or_question']}")
        if it.get("choice"):
            click.echo(f"   choice: {it['choice']}")
        replaced = it.get("replaced_by")
        for cur in ([replaced] if isinstance(replaced, dict) else replaced or []):
            click.echo(f"   now in force: {cur['id']}  {cur['choice']}")
        _echo_meta(it, "   ")
        if it.get("source_pointers"):
            click.echo(f"   sources: {json.dumps(it['source_pointers'], ensure_ascii=False)}")
        click.echo(f"   trust: {it['trust']}")
        if it["trust"] == TRUST_UNTRUSTED:
            echo_framed(it["snippet"])
        elif it["snippet"]:
            click.echo(f"   {it['snippet']}")
    for hit in r.get("decision_matches", []):
        label = f" ({hit['matched']})" if hit.get("matched") else ""
        if hit.get("matched_id"):
            label += f" {hit['matched_id']}"
        click.echo(f"   matches {hit['matched_field']}{label}  {hit['scope']}  mima read {hit['id']}")
        click.echo(f"   {hit['choice']}")
    for hit in r.get("source_matches", []):
        label = " [outdated]" if hit.get("label") else ""
        click.echo(f"   source text{label}  {hit['scope']}  mima read {hit['report_id']} --offset {hit['offset']}")
        if hit["heading"]:
            echo_framed(hit["heading"])
        for cur in hit.get("replaced_by", []):
            click.echo(f"   now in force: {cur['id']}  {cur['choice']}")
    click.echo(f"({EVIDENCE_NOTICE})")


def _show_choices(result):
    click.echo(f"{result['scope']}  {result['count']} ranked active decision(s)")
    for item in result["items"]:
        click.echo(f"{item['id']}  {item['choice']}")
        if "snippet" in item:
            echo_framed(item["snippet"])
    for hit in result.get("decision_matches", []):
        click.echo(f"Suggestion: {hit['id']}  {hit['choice']}")
    for old in result.get("superseded", []):
        click.echo(f"Superseded: {old['id']}")
        if current := old["replaced_by"]:
            click.echo(f"   now in force: {current['id']}  {current['choice']}")
    click.echo(f"({EVIDENCE_NOTICE})")
