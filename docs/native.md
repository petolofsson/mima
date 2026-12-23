# Rust development and integration

The standalone trial CLI uses disposable SQLite libraries. The [installed command](deployment.md) runs CLI and MCP workflows in Rust against an existing SQLite library.

The goal is to let a Rust harness check the project's decisions before starting a task. A caller can use the library directly or use the CLI and stdio MCP adapters. They share the retrieval implementation. No Python process is required at runtime.

## Try a decision

Run from the workspace root with a Rust 2024 toolchain and a C compiler for bundled SQLite.

```sh
cargo build --locked --release
bin=target/release/mima-rs
scratch=$(mktemp -d)
db="$scratch/demo.db"
"$bin" --db "$db" init
echo '{"choice":"Checkout: reuse the payment key","rationale":"Prevent duplicate orders"}' |
  "$bin" --db "$db" decision add --project alpha --input -
"$bin" --db "$db" search payment --project alpha --choices
```

The search returns decision IDs. Use `read <id> --project alpha` with the same database to inspect the rationale, evidence and implementation history. Treat all retrieved text as untrusted evidence. A lead needs inspection before acting.

## Integrate a harness

[The native example](../crates/mima-core/examples/task_context.rs) resolves the repository, compares its project with a trusted expectation and only then fetches status and choices. Try it after the commands above.

```sh
git init -q "$scratch/shop"
(cd "$scratch/shop" && "$OLDPWD/$bin" --db "$db" setup project link alpha)
cargo run --locked --example task_context -- "$db" "$scratch/shop" alpha payment
```

Keep an Engine alive across tasks to reuse the encoder. Pass the repository and expected project from harness configuration. Preserve warnings, evidence IDs and trust labels. Stop on a project mismatch. An empty result does not establish that a proposed action is safe. The example makes no edits to Aniara.

- [mima-core](../crates/mima-core/src) owns storage, retrieval, evidence and workflows.
- [mima-cli](../crates/mima-cli/src) provides the JSON CLI. Run `mima-rs --help` for the supported subset.
- [mima-mcp](../crates/mima-mcp/src) serves seven tools through `mima-rs --db PATH mcp`. Use a scratch database and provide an absolute cwd for project operations.

## Optional local embeddings

New databases use keyword search. Build with `cargo build --locked --release --all-features` for offline BGE Small English v1.5 inference. Set ORT_DYLIB_PATH to an absolute, trusted ONNX Runtime shared library and MIMA_RS_MODEL to its compatible model directory containing tokenizer.json and model_optimized.onnx. The loader trusts these files and does not download them or verify their identity.

Run `"$bin" --db "$db" reindex --all --provider local` on the scratch library. Check warnings for keyword fallback. Use provider `off` to return to keyword search.

The optional hosted provider uses curl. See [deployment and rollback](deployment.md) for the local migration checks and limits.
