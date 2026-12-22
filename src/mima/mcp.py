"""Minimal zero-dependency stdio MCP server for Mima."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO

import click

from mima import __version__, diagnostics, lookup, responses
from mima.config import resolve_db_path
from mima.db import connect
from mima.errors import MimaError, UsageError

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mima_next",
        "description": "List recorded decisions, unreviewed reports, awaiting requests, and the next step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {"type": "boolean", "default": False,
                            "description": "Start with project counts, warnings and next action. Omit for full lists."},
                "project": {"type": "string", "description": "Project slug (default: detect from cwd)."},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_search",
        "description": "Search decisions, findings, reports and requests. For project decisions use choices=true at limit 10. Read relevant decisions. Retry unresolved conditions at 30. Check decision_matches and source_matches even at zero hits. Read sources by report_id and offset.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords."},
                "choices": {"type": "boolean", "default": False,
                            "description": "One project's decision choices and up to three excerpts. Implies decision type. Superseded hits appear separately."},
                "compact": {"type": "boolean", "default": False,
                            "description": "Preview all hits. Use mima_read for deferred decision rationales."},
                "project": {"type": "string", "description": "Project slug (default: detect from cwd)."},
                "scope": {"type": "string", "enum": ["project", "general", "all"]},
                "types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["decision", "finding", "report"]},
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_read",
        "description": "Read a decision, report (paged via offset, or outline_only / section), request, implementation, or verification.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Record ID (dec_*, rep_*, req_*, imp_*, ver_*)."},
                "offset": {"type": "integer", "minimum": 0, "description": "Character offset for report pages."},
                "outline_only": {"type": "boolean", "description": "Reports: return metadata and heading outline only."},
                "section": {"type": "string", "description": "Reports: return only the matching Markdown heading section."},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_ask",
        "description": "Register a research brief, copy paste-ready prompt to clipboard, and start listener.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Research brief (first line is the question)."},
                "project": {"type": "string", "description": "Project slug (default: detect from cwd)."},
                "scope": {"type": "string", "enum": ["general"]},
                "copy": {"type": "boolean", "description": "Copy prompt to clipboard (default: true)."},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_wait",
        "description": "Wait for a copied browser-AI answer to be imported (or import if already copied).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "description": "Optional req_* ID (default: any waiting)."},
                "timeout": {"type": "integer", "minimum": 1, "description": "Timeout in seconds (default: 1800)."},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_import",
        "description": "Import a research answer directly into Mima (optionally with a courier draft digest).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Full markdown/text of the answer."},
                "request_id": {"type": "string", "description": "Optional req_* ID (default: from Mima-Request line)."},
                "provider": {"type": "string", "description": "Provider label (e.g. 'gemini-web')."},
                "project": {"type": "string", "description": "Project slug for standalone reports."},
                "scope": {"type": "string", "enum": ["general"]},
                "summary": {"type": "string", "description": "Optional draft 1-line summary."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional draft tags."},
                "findings": {"type": "array", "items": {"type": "string"}, "description": "Optional draft findings."},
                "uncertainties": {"type": "array", "items": {"type": "string"}, "description": "Optional draft uncertainties."},
                "citations": {"type": "array", "items": {"type": "string"}, "description": "Optional draft citations."},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mima_decision",
        "description": "Review a report, add a decision, record an implementation, or verify one.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["review", "add", "implement", "verify"]},
                "cwd": {"type": "string", "description": "Working directory of the git repo."},
                "report_id": {"type": "string", "description": "For review: rep_* ID."},
                "findings": {"type": "array", "items": {"type": "string"}, "description": "For review."},
                "uncertainties": {"type": "array", "items": {"type": "string"}, "description": "For review."},
                "citations": {"type": "array", "items": {"type": "string"}, "description": "For review."},
                "summary": {"type": "string", "description": "For review: optional 1-line summary."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "For review: optional tags."},
                "project": {"type": "string", "description": "For add: project slug (default: from cwd)."},
                "choice": {"type": "string", "description": "For add: '<subject>: <what was chosen>'."},
                "rationale": {"type": "string", "description": "For add: why it was chosen."},
                "rules_out": {"type": "string", "description": "For add: optional rejected approach or constraint."},
                "reports": {"type": "array", "items": {"type": "string"}, "description": "For add: rep_* IDs."},
                "supersedes": {"type": "string", "description": "For add: dec_* ID or 'none'."},
                "decision_id": {"type": "string", "description": "For implement: dec_* ID."},
                "repo": {"type": "string", "description": "For implement: repo name."},
                "change_ref": {"type": "string", "description": "For implement: commit SHA, branch, or PR."},
                "implementation_id": {"type": "string", "description": "For verify: imp_* ID."},
                "status": {"type": "string", "enum": ["pass", "fail", "partial"], "description": "For verify."},
                "notes": {"type": "string", "description": "For implement or verify."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


def _run_cli(
    args: list[str],
    *,
    stdin_text: str | None = None,
    cwd: str | None = None,
    db: str | None = None,
    actor: str | None = None,
) -> tuple[bool, str]:
    """Invoke Mima's Click CLI in-process and return (is_error, json_text)."""
    from mima.cli import cli

    full_args = ["--json"]
    if db:
        full_args.extend(["--db", db])
    if actor:
        full_args.extend(["--actor", actor])
    full_args.extend(args)

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    prev_cwd = os.getcwd()
    prev_stdin = sys.stdin
    try:
        if cwd:
            target = Path(cwd)
            if not target.is_dir():
                return True, json.dumps({"ok": False, "error": {"code": "usage", "message": f"cwd not found: {cwd}"}})
            os.chdir(target)
        sys.stdin = io.TextIOWrapper(io.BytesIO((stdin_text or "").encode("utf-8")), encoding="utf-8")
        with diagnostics.preserve_stderr(), contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = cli.main(full_args, prog_name="mima", standalone_mode=False)
        text = out_buf.getvalue().strip() or err_buf.getvalue().strip() or json.dumps({"ok": True})
        is_error = isinstance(rc, int) and rc != 0
        if not is_error:
            try:
                is_error = json.loads(text).get("ok") is False
            except json.JSONDecodeError:
                pass
        return is_error, text
    except MimaError as exc:
        return True, json.dumps({
            "ok": False,
            "exit_code": exc.exit_code,
            "error": {"code": exc.code, "message": exc.message, **({"details": exc.details} if exc.details else {})},
        })
    except click.ClickException as exc:
        return True, json.dumps({"ok": False, "exit_code": exc.exit_code, "error": {"code": "usage", "message": exc.format_message()}})
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        text = out_buf.getvalue().strip() or err_buf.getvalue().strip() or f"exited with code {code}"
        return code != 0, text
    finally:
        sys.stdin = prev_stdin
        os.chdir(prev_cwd)


def _search_connection(db: str | None):
    return contextlib.closing(connect(resolve_db_path(db)))


def _search(arguments: dict[str, Any], db: str | None) -> tuple[bool, str]:
    """Resolve repository scope directly without changing process cwd or stdin."""
    conn = None
    try:
        query = arguments.get("query")
        cwd = arguments.get("cwd")
        limit = arguments.get("limit")
        types = arguments.get("types")
        if not isinstance(query, str):
            raise UsageError("query must be a string")
        for field in ("cwd", "project", "scope"):
            if arguments.get(field) is not None and not isinstance(arguments[field], str):
                raise UsageError(f"{field} must be a string")
        if types is not None and (not isinstance(types, list) or not all(isinstance(t, str) for t in types)):
            raise UsageError("types must be an array of strings")
        if limit is not None and type(limit) is not int:
            raise UsageError("limit must be an integer")
        if cwd and not Path(cwd).is_dir():
            return True, json.dumps({"ok": False, "error": {"code": "usage", "message": f"cwd not found: {cwd}"}})
        with _search_connection(db) as conn:
            data = lookup.search(
                conn, query, cwd=Path(cwd) if cwd else None, project=arguments.get("project") or None,
                scope=arguments.get("scope") or None, types=tuple(types or ()),
                limit=10 if limit is None else limit, choices=arguments.get("choices") is True,
                compact=arguments.get("compact") is True,
            )
            return False, responses.success(conn, data)
    except MimaError as exc:
        return True, responses.failure(conn, exc)
    except (sqlite3.Error, OSError) as exc:
        return True, responses.failure(conn, responses.storage_error(exc))


def _call_tool(name: str, arguments: dict[str, Any], *, db: str | None = None, actor: str | None = None) -> dict[str, Any]:
    cwd = arguments.get("cwd")
    stdin_text: str | None = None
    cli_args: list[str]

    if name == "mima_next":
        cli_args = ["next"]
        if arguments.get("project"):
            cli_args.extend(["--project", arguments["project"]])
    elif name == "mima_search":
        # Provider output must never reach the stdio protocol.
        with (diagnostics.preserve_stderr(), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO())):
            is_error, text = _search(arguments, db)
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    elif name == "mima_read":
        cli_args = ["read"]
        if arguments.get("offset") is not None:
            cli_args.extend(["--offset", str(arguments["offset"])])
        if arguments.get("outline_only"):
            cli_args.append("--outline")
        if arguments.get("section") is not None:
            cli_args.extend(["--section", arguments["section"]])
        cli_args.extend(["--", arguments["id"]])
    elif name == "mima_ask":
        copy = arguments.get("copy", True)
        cli_args = ["ask", "--input", "-", "--copy" if copy else "--no-copy"]
        if arguments.get("project"):
            cli_args.extend(["--project", arguments["project"]])
        if arguments.get("scope"):
            cli_args.extend(["--scope", arguments["scope"]])
        stdin_text = arguments["prompt"]
    elif name == "mima_wait":
        cli_args = ["wait"]
        if arguments.get("timeout") is not None:
            cli_args.extend(["--timeout", str(arguments["timeout"])])
        if arguments.get("request_id"):
            cli_args.extend(["--", arguments["request_id"]])
    elif name == "mima_import":
        cli_args = ["import", "-", "--yes"]
        if arguments.get("request_id"):
            cli_args.extend(["--request", arguments["request_id"]])
        if arguments.get("provider"):
            cli_args.extend(["--provider", arguments["provider"]])
        if arguments.get("project"):
            cli_args.extend(["--project", arguments["project"]])
        if arguments.get("scope"):
            cli_args.extend(["--scope", arguments["scope"]])
        stdin_text = arguments["content"]
    elif name == "mima_decision":
        action = arguments.get("action")
        if action == "review":
            report_id = arguments.get("report_id") or ""
            payload: dict[str, Any] = {
                "findings": arguments.get("findings") or [],
                "uncertainties": arguments.get("uncertainties") or [],
                "citations": arguments.get("citations") or [],
            }
            if arguments.get("summary") is not None:
                payload["summary"] = arguments["summary"]
            if arguments.get("tags") is not None:
                payload["tags"] = arguments["tags"]
            cli_args = ["decision", "review", "--input", "-", "--", report_id]
            stdin_text = json.dumps(payload)
        elif action == "add":
            payload = {
                "choice": arguments.get("choice"),
                "rationale": arguments.get("rationale"),
                "reports": arguments.get("reports") or [],
            }
            if arguments.get("rules_out") is not None:
                payload["rules_out"] = arguments["rules_out"]
            if arguments.get("supersedes") is not None:
                payload["supersedes"] = arguments["supersedes"]
            cli_args = ["decision", "add", "--input", "-"]
            if arguments.get("project"):
                cli_args.extend(["--project", arguments["project"]])
            stdin_text = json.dumps(payload)
        elif action == "implement":
            cli_args = [
                "decision", "implement",
                "--decision", arguments.get("decision_id") or "",
                "--repo", arguments.get("repo") or "",
                "--ref", arguments.get("change_ref") or "",
            ]
            if arguments.get("notes") is not None:
                cli_args.extend(["--notes", arguments["notes"]])
        elif action == "verify":
            cli_args = [
                "decision", "verify",
                "--implementation", arguments.get("implementation_id") or "",
                "--status", arguments.get("status") or "",
            ]
            if arguments.get("notes") is not None:
                cli_args.extend(["--notes", arguments["notes"]])
        else:
            return {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": {"code": "usage", "message": f"unknown action: {action!r}"}})}], "isError": True}
    else:
        return {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": {"code": "not_found", "message": f"unknown tool: {name!r}"}})}], "isError": True}

    if name == "mima_next" and arguments.get("compact") is True:
        cli_args.append("--compact")
    is_error, text = _run_cli(cli_args, stdin_text=stdin_text, cwd=cwd, db=db, actor=actor)
    if not is_error and name == "mima_import" and any(
        arguments.get(k) is not None for k in ("summary", "tags", "findings", "uncertainties", "citations")
    ):
        imp_data = json.loads(text)
        draft_payload: dict[str, Any] = {
            "findings": arguments.get("findings") or [],
            "uncertainties": arguments.get("uncertainties") or [],
            "citations": arguments.get("citations") or [],
        }
        if arguments.get("summary") is not None:
            draft_payload["summary"] = arguments["summary"]
        if arguments.get("tags") is not None:
            draft_payload["tags"] = arguments["tags"]
        d_err, d_text = _run_cli(
            ["decision", "review", imp_data["report_id"], "--draft", "--input", "-"],
            stdin_text=json.dumps(draft_payload), cwd=cwd, db=db, actor=actor,
        )
        if d_err:
            failure = json.loads(d_text)
            if failure.get("error", {}).get("code") != "already_reviewed":
                failure.update(report_id=imp_data["report_id"], import_status=imp_data["status"])
                return {"content": [{"type": "text", "text": json.dumps(failure)}], "isError": True}
            imp_data["draft_skipped"] = "already_reviewed"
        else:
            imp_data["draft_digest"] = json.loads(d_text)["digest"]
        text = json.dumps(imp_data, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def handle_message(msg: dict[str, Any], *, db: str | None = None, actor: str | None = None) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request/notification and return a response (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params", {})

    # Notifications have no id and expect no response.
    if req_id is None:
        return None

    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        client_ver = params.get("protocolVersion")
        proto = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mima", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "arguments must be an object"}}
        try:
            result = _call_tool(name, arguments, db=db, actor=actor)
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, *, db: str | None = None, actor: str | None = None) -> None:
    """Run the newline-delimited JSON-RPC 2.0 stdio loop until EOF."""
    db = str(resolve_db_path(db))  # Resolve once, before tool calls switch working directories.
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
        else:
            if not isinstance(msg, dict):
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            else:
                resp = handle_message(msg, db=db, actor=actor)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()
