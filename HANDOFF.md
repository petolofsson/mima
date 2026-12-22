# Developing Mima

Start with the [setup guide](SETUP.md) and [architecture notes](docs/architecture.md).
The CLI and MCP tools share a SQLite library. Preserve existing libraries,
record IDs and project links when changing storage or search.

## Check a change

Run from the root of a Git checkout with Python 3.12 or newer and uv.
The test suite and demo use temporary databases. Install jq to run the
two optional offline display tests.

```sh
uv sync --locked
uv run --locked pytest
uv run --locked python -m mima.demo
```

For manual tests, use a temporary Git repository and set `MIMA_DB` to a
new file in a temporary directory. Set `MIMA_NO_EMBED=1` and
`MIMA_NO_LISTEN=1` to disable embedding calls and clipboard monitoring.
Keep private library content, credentials and diagnostic logs out of Git.

## Review a change

- Exercise both CLI and MCP paths for shared operations. Keep retrieved
  evidence visibly untrusted and preserve its original bytes.
- For search changes, check project isolation, explicit replacements,
  missing embeddings and rules that depend on a separate prerequisite.
  Check which action the evidence supports and when it is insufficient.
- Keep the installed agent routine and [its documentation](docs/orchestrator-instructions.md)
  in sync. Preview the block with `mima setup agent --print`.
- Check [browser handoffs](docs/live-browser-checklist.md) separately.
  Simulated clipboard answers cannot verify the behavior of a live browser.
