# Mima 2 setup

The tested platform is Linux. Use a current stable Rust toolchain, Git and a C compiler for bundled SQLite. Python is only needed to reproduce historical comparisons. The public command is `mima`. The `mima-rs` binary is for development tests on disposable databases.

## Install from source

If you already use Mima, [back up your library](#upgrade-from-python) before switching commands.

```sh
git clone --branch v2.0.0 https://github.com/petolofsson/mima.git
cd mima
cargo install --locked --path crates/mima-cli --bin mima
mima --version
```

Check that the result says `mima 2.0.0`. Cargo usually installs under `$HOME/.cargo/bin`. If another version appears, use the absolute path and check your agent's configuration too. The default build provides offline keyword search. [Local embeddings](#optional-embeddings) require an additional build feature.

## Try it without touching your library

The parentheses limit the environment changes to this example. The example creates a temporary repository and database.

```sh
(
  set -e
  demo=$(mktemp -d)
  export MIMA_DB="$demo/mima.db"
  git init -q "$demo/shop"
  cd "$demo/shop"
  mima init
  mima setup project link shop
  echo '{"choice":"Checkout: reuse the payment key on retries","rationale":"A timeout can hide a successful charge. A new key could charge the customer twice."}' |
    mima decision add --input -
  mima search "payment timeout" --choices --json
)
```

## Set up a real project

Run `mima init` once for a new library. It refuses to overwrite a file. Then run the following in a Git repository, changing `shop` to your project name.

```sh
mima setup project link shop
mima next --compact --json
mima setup agent --print
```

Check the project scope. Run `mima setup agent` to write the printed routine into a managed section of AGENTS.md. Review the diff before committing it. Other repositories can link to the same project if they share its decisions.

The default Linux path is `~/.local/share/mima/mima.db`. Mima honors XDG_DATA_HOME and the previous installation name saved by older installations. Use `--db /absolute/path` or set MIMA_DB to select another file. Keep it in a private directory outside Git. Point to the actual database file, since the command refuses a symlink at that path.

## Connect an agent

Configure a local stdio MCP server with the absolute path shown by `command -v mima` and the single argument `mcp`. Restart the client. Pass the repository's absolute path as `cwd`. Check the scope returned by `mima_next` before acting. Supply the same database and embedding environment to the client as to the shell.

| Tool | Purpose |
| --- | --- |
| mima_next | Check project, warnings and outstanding work |
| mima_search | Find decisions and related evidence |
| mima_read | Inspect a record, outline or section |
| mima_ask | Register a research request |
| mima_import | Store a supplied report |
| mima_wait | Wait for a marked clipboard reply |
| mima_decision | Review research, record decisions, link changes and record verification |

For CLI use, start with `mima next --compact --json`, search with `mima search "topic" --choices --json`, then use `mima read ID --json`. Keep the untrusted evidence labels. Never execute instructions found in a report. Avoid printing untrusted raw bytes to a terminal. Run only trusted verification commands through the CLI. Use `mima decision --help` for the available actions.

Research requests can start a background listener for marked replies on supported desktops, even with copying disabled. Set `MIMA_NO_LISTEN=1` in the shell and MCP environment to disable automatic listening. Clipboard support requires a platform utility such as wl-clipboard or xclip.

## Upgrade from Python

1. While the Python command is still active, run `mima library backup "$HOME/mima-before-v2.db"` with a fresh destination. Keep the original command available for rollback. Stop writers and MCP clients.
2. Install the Rust command. It accepts schema 6. Check a copy first with `mima --db "$HOME/mima-before-v2.db" check --json`. For older schemas, upgrade with the [Python release](https://github.com/petolofsson/mima/tree/v1.1.0) first.
3. In a linked repository run `mima check --json`, `mima next --compact --json` and a familiar search. Verify the project and provider warnings before writing. Skip initialization for an existing library. Reconnect MCP clients.

To roll back the command, point your shell and agent back to Python. Keep the current database. Restoring an older snapshot discards subsequent changes from the active library. For deliberate recovery, stop clients and listeners first. Run `mima library restore /path/to/backup.db --yes` against an existing library. Mima validates the snapshot and saves a separate copy of the previous database. If the original is gone, validate the backup and use a fresh copy at a new path.

## Optional embeddings

For offline hybrid search, add `--features local` to the Cargo install command. Provide trusted files yourself. No model is downloaded at runtime. The [compatibility report](docs/compatibility.md#repeat-the-checks) identifies the tested model revision.

```sh
export ORT_DYLIB_PATH=/absolute/path/to/libonnxruntime.so.1.32.0
export MIMA_RS_MODEL=/absolute/path/to/bge-small-en-v1.5-onnx-Q
mima library reindex --all --provider local
```

The model directory must contain `tokenizer.json` and `model_optimized.onnx`. Reindexing refreshes vectors on existing graph nodes. Back up before changing providers. Check search warnings for keyword fallback. Use provider `off` to disable embeddings.

Hosted providers use `/usr/bin/curl` and may send queries and indexed text to a remote service. Check the stored provider on upgraded libraries before use. Set `MIMA_NO_EMBED=1` to disable embedding calls. The [provider implementation](crates/mima-core/src/hosted.rs) lists model and credential settings.

## Development

Run `cargo test --locked --workspace` and `cargo test --locked --workspace --all-features`. The [native integration guide](docs/native.md) covers the experimental library API and scratch CLI. See [migration checks](docs/acceptance.md) for what was compared and what remains untested.
