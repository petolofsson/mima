"""`mima` command-line interface.

Every command accepts the global options --db, --json and --actor
(either before or after the sub-command name). Exit codes: 0 success,
1 runtime/validation error, 2 usage error, 3 not found, 4 conflict/safety refusal.
"""

from __future__ import annotations

import os
import sys

import click

from mima import __version__
from mima.cli_admin import library_group, refresh_cmd, setup_group
from mima.cli_capture import ask, import_cmd, listen_cmd, wait_cmd
from mima.cli_common import CONTEXT_SETTINGS, MimaGroup, _meta, explicit_actor, global_options
from mima.cli_decision import decision_group
from mima.cli_lookup import next_cmd, pending_cmd, read, search


@click.group(cls=MimaGroup, context_settings=CONTEXT_SETTINGS)
@click.version_option(__version__, "--version")
@global_options
def cli() -> None:
    """Mima keeps research and decision history for coding agents on this machine.

    Run `mima setup project` to see or set the current Git repository’s project.
    Outside a repo, new research goes to the general scope. --project always wins.

    \b
    Workflow   ask -> (browser AI answers) -> wait (or import) -> read
    next       shows what is waiting and what to do.
    Groups     decision (add, review, implement, verify),
               setup (project, agent), library (backup, restore, reindex)

    Exit codes: 0 ok, 1 validation/runtime, 2 usage, 3 not found, 4 conflict/safety refusal.
    """


for command in (
    ask, import_cmd, listen_cmd, wait_cmd, next_cmd, pending_cmd, read, search,
    decision_group, library_group, setup_group, refresh_cmd,
):
    cli.add_command(command)


@cli.command("mcp", context_settings=CONTEXT_SETTINGS)
@global_options
@click.pass_context
def mcp_cmd(ctx):
    """Run the local stdio MCP server with seven mima_* tools."""
    from mima import mcp as mcp_mod

    mcp_mod.serve(db=_meta(ctx, "db"), actor=explicit_actor(ctx))


def main() -> None:
    try:
        cli(prog_name="mima")
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115
        except OSError:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
