# Private migration rehearsal, 2026-12-23

For the public command use [SETUP.md](../SETUP.md). The following describes the pinned deployment example used during migration.

The local Unix adapter builds with `cargo build --offline --locked --release --example installed --all-features`. The standalone mima-rs command retains its scratch write guard. The installed binary uses a separate private configuration, a pinned SQLite file, packaged BGE model and ONNX Runtime. Keep the existing Python installation available.

## Native runtime

The installed CLI and all seven stdio MCP tools use Rust. The private launcher sets ORT_DYLIB_PATH and MIMA_RS_MODEL before executing the binary. Its adjacent install.json records the absolute database path in `db` and the file identity in `device` and `inode`. A changed identity requires revalidation. Keep the executable, configuration and model files in a trusted private directory. The identity check guards against accidental replacement.

The deployment targets schema 6. Use explicit scratch initialization for disposable writes. Restricted readers can use checkpointed snapshots. A nonempty WAL precludes immutable fallback. Restore validates a staged copy and preserves the installed file identity. The migration rehearsal refreshed existing graph nodes only. The [subsequent repair fix](python-parity.md) makes a full reindex rebuild derived search data from source records. Switching executables still leaves the database unchanged.

The local provider uses BGE Small English v1.5. Hosted embeddings use /usr/bin/curl on explicit configuration. Clipboard operations require desktop utilities. The deployment rehearsal excludes real hosted credentials and desktop clipboard interaction. Human output and error details can differ from Python.

## Evidence

A schema 6 backup contained 710 decisions, 248 reports, 103 requests, 282 implementations and 268 verifications. On a detached copy, 58 searches across 10 projects matched ordered IDs in the Python CLI. Queries came from the first five words of up to three decision titles per project, with and without choices mode. This measures compatibility. It gives no independent estimate of task accuracy.

The first rehearsal exposed two differences. Status selected a different action. The native implementation now matches the complete compact status on the rehearsal project. A decision addition reprocessed eight existing nodes and removed 54 existing similarity edges. The revised test checks that all previous nodes, edges, indexed items and decisions survive an ordinary addition and that only one node is added.

The regression replay matched 274 paired searches. With Python absent from PATH the detached exercise ran all seven MCP calls, drafts, review, pending, setup, trace, command verification and backup/restore. Python separately verified readback and rollback.

Run the rehearsal after configuring the [test environment](compatibility.md#repeat-the-checks) and building the installed example. Use a validated backup with local BGE vectors, the absolute original Python CLI and an existing linked repository. The test makes a disposable copy.

```sh
python3 tests/deployment.py "$BACKUP" "$PYTHON_CLI" "$LINKED_REPO"
```

The exercise includes a conflicting project, duplicate refusal, local vectors, implementation and verification, supersession, Python readback and backup, file replacement refusal and Python rollback. Live checks use read operations and validated online snapshots. An empty WAL can remain after a read. Compare consistent SQLite snapshots including committed changes and exclude the 100-byte SQLite header, which changes during backup.

## Rollback

Run the private release's rollback script to restore the previous command symlink, then restart MCP clients. The previous hybrid release has its own rollback script to return to Python. Neither rollback rewrites SQLite. It refuses to overwrite a command changed since deployment. This keeps subsequent records. Restoring a historical database is a separate recovery operation that can discard new work and should never be part of routine command rollback.
