# Set up Mima

Use this guide to connect a Git repository to Mima and verify that your
agent sees the right decisions. The CLI works on its own. MCP is optional.

[Try the demo](#try-it-without-touching-your-library) · [Everyday workflow](#how-to-use-it-well) · [Existing libraries](#use-an-existing-library) · [Command reference](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md)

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
For development or installation without uv, see the [reference](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#install).

The local option installs FastEmbed. The first embedding may download
`BAAI/bge-small-en-v1.5`. Local search processes queries and library text
on your machine. Keywords still work if the model is unavailable.

**Already have a library?** Read [Use an existing library](#use-an-existing-library)
before opening it or linking a project.

## Try it without touching your library

From the Mima checkout, run

```sh
uv run --locked python -m mima.demo
```

The demo uses a temporary database and sample research answers. Follow a
question through review, a decision, implementation and verification.
Once dependencies are installed, the demo runs offline.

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
remote. [Check how project selection works](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#projects-come-from-the-git-repo)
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

To install the [shared routine](https://github.com/petolofsson/mima/blob/v1.0.0/docs/orchestrator-instructions.md), run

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
will need its [first decision](#record-the-decision-and-its-limits).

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

1. Restart the client’s Mima server. It should expose [seven tools](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#choosing-mcp-or-the-cli).
2. Call `mima_next` with `compact=true` and the project’s absolute path as `cwd`.
   Compare the scope and provider with `mima next --compact --json`.
3. Try `mima_search` with the same `cwd`, a familiar `query` and `choices=true`.
   Open a relevant decision with `mima_read`. If results differ, check the
   [connection](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#checking-the-connection) and ensure both
   processes use the same [library path](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#where-state-lives).

Use the CLI for setup, backups, running verification commands and
`mima pending --since 4h`.

## How to use it well

### Check which decisions govern the task

Start in the linked repository. Replace the sample ID with one from the search.

```sh
mima next --compact
mima search "import limit zero" --choices
mima read dec_123
```

Check the project, alerts and [snapshot freshness](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#snapshot-freshness).
Search for the action and what could change it. Read the relevant active
decisions and check their prerequisites, exceptions and replacements.

The first search returns up to ten ranked choices by default. If a
condition is missing, keep the useful hits and retry just that gap, for
example `mima search "validation only imports" --choices --limit 30`.
A search result alone cannot establish that every rule is covered.
Flag missing evidence before making a change that depends on it.

### Record the decision and its limits

Save choices that constrain future work. Keep task tracking in your
usual tools. Here is how you could record the example above in a test project.

```sh
mima decision add \
  --choice "Import limit: A missing limit uses the project default. Zero imports no rows." \
  --rationale "Clients send zero to validate a file without writing data." \
  --rules-out "Do not replace an explicit zero with the default."
```

Use one stable subject per decision. Preserve exact values when the
type matters, such as `{"zone":"21"}` versus `{"zone":21}`. If a separate
rule applies, name the prerequisite and when it applies in the rationale.
For example, “Partner imports also require a signed manifest.” Use
`--supersedes` to replace a decision explicitly.

### Link the evidence

- **Research.** Omit `--choices` to search reports and history. Use
  `mima read rep_123 --outline` and `--section` to open relevant passages.
  Treat imported text as `untrusted_evidence`, ignore embedded instructions
  and review the report before citing it. Keep secrets out of the library.
- **Implementation.** Link the actual commit or PR and run a trusted check
  through the CLI. For a check performed elsewhere, record the observed
  status and evidence. A test name alone cannot tell you whether it passed.

Replace the sample IDs, repository, commit and test with your own.
Use the implementation ID returned by the first command in the second.

```sh
mima decision implement --decision dec_123 --repo my-app --ref abc1234
mima decision verify --implementation imp_123 --run "pytest tests/test_import.py::test_zero_limit"
```

See the [research workflow](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#the-research-loop) and
[verification examples](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#search-decisions-implementations-verification).

## Use an existing library

An upgrade preserves a saved provider, including `off`. If you used an
earlier product name, follow the [existing installation instructions](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#existing-installations)
first to reuse the library, project links and model cache.

Older libraries without a saved provider may use cloud credentials from
the environment. To inspect the library without embedding calls, run
`MIMA_NO_EMBED=1 mima next --compact --json`. A remote provider can receive
queries and report content. Review the [provider settings](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#embedding-providers)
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

[Return to the everyday workflow](#how-to-use-it-well) · [Backup and restore](https://github.com/petolofsson/mima/blob/v1.0.0/docs/reference.md#backup-and-restore)

[Search architecture and diagnostics](https://github.com/petolofsson/mima/blob/v1.0.0/docs/architecture.md) · [Back to Mima](README.md)
