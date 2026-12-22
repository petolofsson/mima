"""Library maintenance, repository links and routine installation."""

from pathlib import Path

import click

from mima import agent as agent_mod
from mima import maintenance, projects, providers
from mima.cli_common import (
    CONTEXT_SETTINGS, MimaGroup, _yaml, check_state_paths, emit, explicit_actor, get_conn,
    global_options, json_mode,
)
from mima.errors import ConfirmationRequired, NotFound, UsageError


@click.group("setup", cls=MimaGroup, context_settings=CONTEXT_SETTINGS)
@global_options
def setup_group() -> None:
    """One-time setup: link this repo to a project, install the agent routine."""


@click.group("library", cls=MimaGroup, context_settings=CONTEXT_SETTINGS)
@global_options
def library_group() -> None:
    """Back up, restore or reindex the library."""


# --------------------------------------------------------------------------- maintenance


@library_group.command("backup", context_settings=CONTEXT_SETTINGS)
@click.argument("dest", type=click.Path(dir_okay=False, path_type=Path))
@global_options
@click.pass_context
def backup(ctx, dest):
    """Online backup of the library to a new file (validated before it is kept)."""
    conn = get_conn(ctx)
    result = maintenance.backup(conn, dest)
    emit(result, lambda r: click.echo(f"backup written: {r['backup']} ({r['bytes']} bytes, sha256 {r['sha256']}, "
                                      f"integrity {r['integrity']})\n" + _yaml({"counts": r["counts"]})))


@library_group.command("restore", context_settings=CONTEXT_SETTINGS)
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True, help="Replace the live database without prompting.")
@global_options
@click.pass_context
def restore(ctx, src, yes):
    """Validate a backup and atomically replace the live database (the old file is kept as .bak)."""
    path = check_state_paths(ctx)  # never opens the (possibly corrupt) live database
    if not yes and not json_mode(ctx):
        try:
            maintenance.restore(path, src, yes=False)
        except ConfirmationRequired as exc:
            click.echo(exc.message)
            click.echo(_yaml(exc.details))
            try:
                yes = click.confirm("Replace the live database?", default=False)
            except click.Abort:
                yes = False
            if not yes:
                raise ConfirmationRequired("restore not confirmed; nothing changed", details=exc.details) from None
    result = maintenance.restore(path, src, yes=yes)
    emit(result, lambda r: click.echo(
        f"restored {r['restored']} from {r['from']} (integrity {r['integrity']})"
        + (f"; previous database saved as {r['previous_db_saved_as']}" if r["previous_db_saved_as"] else "")
        + "\n" + _yaml({"counts": r["counts"]})))


@library_group.command("reindex", context_settings=CONTEXT_SETTINGS)
@click.option("--provider", type=click.Choice(providers.PROVIDERS),
              help="Save a provider for CLI and MCP. Use --all to switch. off keeps stored vectors.")
@click.option("--all", "all_items", is_flag=True, help="Re-embed every report and decision (e.g. after switching models).")
@global_options
@click.pass_context
def reindex_cmd(ctx, all_items, provider):
    """Backfill section FTS5 and weighted vector graph nodes (default: missing vectors only)."""
    conn = get_conn(ctx)
    result = maintenance.reindex(conn, all_items=all_items, provider=provider)
    if provider == "off":
        emit(result, lambda r: click.echo("Embeddings disabled. Stored vectors retained."))
        return
    emit(result, lambda r: click.echo(
        (f"Saved embedding provider: {provider}\n" if provider else "")
        + f"reindexed {r['reports_reindexed']} report(s), {r['decisions_reindexed']} decision(s) "
        f"-> {r['vector_nodes']} vector node(s), {r['similar_edges']} similar_to edge(s)"
        + (f"\nNo new vectors for {r['items_without_new_vectors']} item(s) "
           "(embedding disabled or unavailable)" if r.get("items_without_new_vectors") else "")
        + (f"\nStill missing vectors: {r['missing_vectors']}" if r.get("missing_vectors") else "")
    ))


# --------------------------------------------------------------------------- project (repo links)


def _current_repo() -> projects.Repo:
    repo = projects.detect_repo()
    if repo is None:
        raise UsageError("not inside a git repo; outside a repo Mima uses the general scope")
    return repo


@setup_group.group("project", cls=MimaGroup, invoke_without_command=True, context_settings=CONTEXT_SETTINGS)
@global_options
@click.pass_context
def project_group(ctx):
    """Show which project this git repo belongs to (`link` / `unlink` change it)."""
    if ctx.invoked_subcommand is not None:
        return
    conn = get_conn(ctx)
    repo = projects.detect_repo()
    if repo is None:
        res = {"repo_root": None, "remote_url": None, "project_slug": None, "scope": projects.GENERAL}
    else:
        slug = projects.linked_project(conn, repo)
        res = {"repo_root": repo.root, "remote_url": repo.remote, "project_slug": slug,
               "scope": projects.scope_label("project", slug) if slug else None,
               "suggested_project": None if slug else repo.suggested_slug}

    def text_out(r):
        if r["repo_root"] is None:
            click.echo("Not inside a git repo: new research goes to the general scope.")
        elif r["project_slug"]:
            click.echo(f"{r['repo_root']} -> project {r['project_slug']}")
        else:
            click.echo(f"{r['repo_root']} has no Mima project yet; start one with "
                       f"`mima setup project link {r['suggested_project']}`")

    emit(res, text_out)


@project_group.command("link", context_settings=CONTEXT_SETTINGS)
@click.argument("name", required=False, metavar="[NAME]")
@global_options
@click.pass_context
def project_link(ctx, name):
    """Link this git repo to project NAME (default: the repo's folder name). Creates it if new."""
    conn = get_conn(ctx)
    repo = _current_repo()
    slug = name or repo.suggested_slug
    existed = projects.project_exists(conn, slug)
    previous = projects.linked_project(conn, repo)
    res = {**projects.link(conn, repo, slug), "existing_project": existed, "previous_project": previous}

    def text_out(r):
        what = "existing project" if r["existing_project"] else "new project"
        click.echo(f"linked {r['repo_root']} -> {what} {r['project_slug']}"
                   + (f" (was {r['previous_project']})" if r["previous_project"] and r["previous_project"] != r["project_slug"] else ""))

    emit(res, text_out)


@project_group.command("unlink", context_settings=CONTEXT_SETTINGS)
@global_options
@click.pass_context
def project_unlink(ctx):
    """Forget this repo's project link. Research already recorded keeps its project."""
    conn = get_conn(ctx)
    repo = _current_repo()
    removed = projects.unlink(conn, repo)
    if not removed:
        raise NotFound(f"this repo ({repo.root}) is not linked to a project")
    emit({"repo_root": repo.root, "removed_links": removed},
         lambda r: click.echo(f"unlinked {r['repo_root']}"))


@setup_group.command("agent", context_settings=CONTEXT_SETTINGS)
@click.option("--file", "file", default="AGENTS.md", show_default=True, type=click.Path(path_type=Path),
              help="Agent instruction file to create or update.")
@click.option("--print", "print_only", is_flag=True, help="Print the block instead of writing the file.")
@global_options
@click.pass_context
def setup_agent(ctx, file, print_only):
    """Install/update the Mima orchestrator routine between mima:start/end markers.

    The routine names no project: commands find it from the git repo (see `mima setup project`).
    """
    agent = explicit_actor(ctx) or agent_mod.DEFAULT_AGENT
    result = agent_mod.setup_agent(file=file, agent=agent, print_only=print_only)

    def text_out(r):
        for w in r["warnings"]:
            click.echo(f"warning: {w}", err=True)
        if r["status"] == "printed":
            click.echo(r["block"], nl=False)
        else:
            click.echo(f"{r['status']}: {r['file']}")
            if r["hint"]:
                click.echo(f"hint: {r['hint']}", err=True)

    emit(result, text_out)


@click.command("refresh", context_settings=CONTEXT_SETTINGS)
@global_options
@click.pass_context
def refresh_cmd(ctx):
    """Bring the agent routine up to date in every repo linked to a Mima project.

    Rewrites only the block between the mima markers, in each linked repo's AGENTS.md and
    CLAUDE.md that already has one, keeping the agent it names. Repos no longer on disk are listed.
    """
    conn = get_conn(ctx)
    rows = conn.execute("SELECT repo_root, project_slug FROM repo_links ORDER BY repo_root").fetchall()
    repos = []
    for row in rows:
        root = Path(row["repo_root"])
        entry = {"repo_root": str(root), "project_slug": row["project_slug"], "files": []}
        if not root.is_dir():
            entry["missing"] = True
        else:
            entry["files"] = agent_mod.refresh_repo(root)
        repos.append(entry)
    updated = sum(f["status"] in ("updated", "created") for r in repos for f in r["files"])
    result = {"repos": repos, "updated": updated}

    def text_out(r):
        if not r["repos"]:
            click.echo("no repo is linked to a Mima project yet")
        for repo in r["repos"]:
            if repo.get("missing"):
                click.echo(f"{repo['repo_root']}: not found (moved or deleted?)")
            elif not repo["files"]:
                click.echo(f"{repo['repo_root']}: no routine installed (run `mima setup agent` there)")
            for f in repo["files"]:
                click.echo(f"{f['status']}: {f['file']}" + (f" ({f['reason']})" if f.get("reason") else ""))
        click.echo(f"{r['updated']} file(s) updated.")

    emit(result, text_out)
