# Set up Mima

Use this guide to connect a Git repository to Mima and verify that your
agent sees the right decisions. The CLI works on its own. MCP is optional.

## Install the CLI

You need Git, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/)
on Linux or macOS. To get the 1.0.0 release, run

```sh
git clone --branch v1.0.0 https://github.com/petolofsson/mima.git
cd mima
```

If you already have the source, open the directory containing `pyproject.toml`.
Install from the checkout. The package named `mima` on PyPI belongs to a
different project.

Choose **one** installation.

| Search mode | Command from the Mima checkout | New library |
| --- | --- | --- |
| Local embeddings and keywords (recommended) | `uv tool install '.[local]'` | `local` |
| Keywords only | `uv tool install .` | `off` |

Both install the `mima` command. Run `mima --version` to check your PATH.
If the shell cannot find it, run `uv tool update-shell` and open a new terminal.
For development or installation without uv, see the [reference](docs/reference.md#install).

The local option installs FastEmbed. The first embedding may download
`BAAI/bge-small-en-v1.5`. Local search processes queries and library text
on your machine. Keywords still work if the model is unavailable.

**Already have a library?** Read [Use an existing library](#use-an-existing-library)
before opening it or linking a project.

## Link a project

Switch to the root of the Git repository **you want Mima to remember**.
Check for an existing link first.

```sh
mima setup project
```

If the project is already correct, skip the link command. Otherwise, for
a new project, use the repository folder name by running

```sh
mima setup project link
```

To choose a different name or reuse an existing project, run
`mima setup project link my-app` instead, replacing `my-app` with its slug.
The link lives in the local library. A checkout can also match by Git
remote. [Check how project selection works](docs/reference.md#projects-come-from-the-git-repo)
before changing a link shared by several checkouts.

```sh
mima next --compact --json
```

Look for the expected `scope`, such as `project:my-app`, and the saved
`embedding_provider`. Zero active decisions is normal for a new project.
Resolve any scope mismatch before writing.

## Give your agent the routine

From the same project root, preview the instructions first.

```sh
mima setup agent --print
```

To install the [shared routine](docs/orchestrator-instructions.md), run

```sh
mima setup agent
```

This creates or updates a managed block in `AGENTS.md`. Keep project
rules and role permissions outside the markers. Running setup again
replaces the block and preserves surrounding text. Use `--actor codex`
to name the agent in the routine or `--file CLAUDE.md` to choose another file.

The agent can now use the CLI from this repository. For a first check,
ask it to **confirm the project, find the active decision for a familiar
task and explain any missing evidence before editing**. An empty library
will need its [first decision](README.md#record-the-decision-and-its-limits).

## Connect an MCP client (optional)

Add a local stdio server in the client. A common configuration looks like this.

```json
{
  "mcpServers": {
    "mima": {
      "command": "mima",
      "args": ["mcp"]
    }
  }
}
```

If your client uses a different format, set the command to `mima` and the
single argument to `mcp`. The client starts the process. If its PATH differs
from your shell, use the absolute path printed by `command -v mima`.

1. Restart the client’s Mima server. It should expose [seven tools](docs/reference.md#choosing-mcp-or-the-cli).
2. Call `mima_next` with `compact=true` and the project’s absolute path as `cwd`.
   Compare the scope and provider with `mima next --compact --json`.
3. Try `mima_search` with the same `cwd`, a familiar `query` and `choices=true`.
   Open a relevant decision with `mima_read`. If results differ, check the
   [connection](docs/reference.md#checking-the-connection) and ensure both
   processes use the same [library path](docs/reference.md#where-state-lives).

Use the CLI for setup, backups, running verification commands and
`mima pending --since 4h`.

## Use an existing library

An upgrade preserves a saved provider, including `off`. If you used an
earlier product name, follow the [existing installation instructions](docs/reference.md#existing-installations)
first to reuse the library, project links and model cache.

Older libraries without a saved provider may use cloud credentials from
the environment. To inspect the library without embedding calls, run
`MIMA_NO_EMBED=1 mima next --compact --json`. A remote provider can receive
queries and report content. Review the [provider settings](docs/reference.md#embedding-providers)
before enabling one.

### Switch the whole library to local embeddings

Skip this step if the saved provider is already `local`. Install the local
extra first. Stop older MCP servers and pause writers. Choose a new backup
filename in an existing directory, then run

```sh
mima library backup ~/mima-before-local.db
mima library reindex --all --provider local
mima next --compact --json
```

This rebuilds vectors for **all projects and general research**. Confirm
the provider and check for warnings before restarting MCP clients.
To disable embedding calls while retaining existing vectors, run
`mima library reindex --provider off`.

Imports, reviews and decisions update the index as you work. If the
provider fails, fix the cause and run `mima library reindex` to fill gaps.
You do not need to schedule a full rebuild.

[Return to the everyday workflow](README.md#how-to-use-it-well) · [Backup and restore](docs/reference.md#backup-and-restore)
