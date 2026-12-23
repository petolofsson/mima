# Rust trial on 2026-12-23

**Pre-cutover trial.** See the subsequent [local deployment](deployment.md). See the [Phase 8 and 9 acceptance report](acceptance.md). The core workflow is runnable. The deployment notes supersede this inventory for local use. The reference is Python Mima commit `54d55722c1c484150e6ebe0ae5b4a6fdc02aee6a`. [The CLI inventory](cli.json) describes that reference. It is not a list of supported Rust commands.

## What was measured

Linux, generated libraries, single machine. These are development and regression checks. Agreement with the Python implementation can reproduce its mistakes. No held-out agent tasks or private decision corpus were used to tune this port.

| Check | Observed result |
| --- | --- |
| Python reference suite | 343 passed |
| Native workflow tests | 12 passed with default features and again with local inference enabled |
| Differential ranking | 480 pages, 3,969 hits, same ordering and categories, numeric tolerance 1e-12, unchanged database bytes |
| CLI decision searches | 100/100 matched items, history and supplemental decision matches |
| Additional probes | 120 keyword and 120 hybrid pages matched items, history and ordered decision lead IDs |
| Local encoder | Seven individual 384-component vectors, maximum absolute difference 2.06e-7 or less |
| Local hybrid ranking | 32/32 identical ordered top tens with Python-generated document vectors |
| Interoperability | Python validated Rust records, Rust read a Python decision, rollback and backup/restore passed |
| Interfaces | CLI, MCP handshake, general review, cross-scope rejection and native project mismatch passed |

An earlier probe exposed 11 omitted leads on nine hybrid pages. Candidates displaced from the displayed page still mattered for follow-up evidence. The port now retains those candidates. The probes became regression tests after that correction.

### Process timings

Twenty timed executions per implementation after one warm-up, alternating launch order with five repeated keyword queries on a warm filesystem. Embeddings disabled, release Rust binary, generated library. All 20 primary ID lists matched.

| CLI | Median | Sample p95 |
| --- | ---: | ---: |
| Python | 48.83 ms | 56.92 ms |
| Rust | 2.69 ms | 2.84 ms |

This mostly measures a very short process invocation. It does not measure persistent MCP sessions, model startup, agent accuracy or end-to-end task time. The speed target remains paused.

## Compatibility boundaries

- SQLite schema 6 only. Explicit paths, read-only opens and writes limited to libraries bearing the scratch marker. Backup and restore validate a staged copy and create a fresh destination using hard links. The marker is an accident guard, not access control. Use disposable copies only.
- Research registration, import, review, decisions, supersession, implementation and observed verification work on the tested paths. Command execution, clipboard capture, wait, installation management and older schema migrations are outside this build.
- The example checks the linked Git root. Remote-based discovery is missing. Explicit project selection without cwd is possible. A harness must supply trusted scope and check it before retrieval.
- Search uses a shared native implementation. The contract replay checks ordered result IDs. Complete parity for metadata, malformed markers, pagination, status, errors and all CLI or MCP output fields remains unproven.
- Offline local inference and keyword mode only. No hosted provider or automatic setup. CLI and MCP refresh embeddings after applicable writes. Direct library callers must invoke Engine::refresh and handle failures after committed writes. Similarity rebuilding has quadratic cost.
- Review identified risks around validation, cross-project evidence and dropped leads. The fixes have regression coverage on selected paths. Independent reviewers repeated their reproductions after the fixes. See the acceptance report for remaining limits.

## Repeat the checks

Use a fresh checkout with full Git history. Install the Rust toolchain with rustfmt and Clippy. Prepare a Python environment with the reference dependencies including Click and FastEmbed. The run used Click 8.5.1, FastEmbed 0.10.0 and ONNX Runtime 1.32.0. Provide a trusted offline FastEmbed cache containing Qdrant/bge-small-en-v1.5-onnx-Q.

```sh
mkdir -p target/reference target/tmp
git archive 54d55722c1c484150e6ebe0ae5b4a6fdc02aee6a | tar -x -C target/reference
cargo fetch --locked
export PY=/absolute/path/to/venv/bin/python
export ORT_DYLIB_PATH=/absolute/path/to/libonnxruntime.so.1.32.0
export FASTEMBED_CACHE_PATH=/absolute/path/to/model-cache
export MIMA_RS_MODEL="$FASTEMBED_CACHE_PATH/models--Qdrant--bge-small-en-v1.5-onnx-Q/snapshots/aa8f8b060edb00e03bfdd08813a2949946c8ba55"
bash tests/check.sh
```

The script runs formatting, Clippy, both native configurations, interoperability, differential checks and the timing sample. The separate Python reference suite requires pytest and a Git index for its documentation checks. Run it in the extracted reference directory with a clean environment and the reference development dependencies.

```sh
git init -q
git add .
PYTHONPATH="$PWD/src" python -B -m pytest -q
```

## Before Phase 10

1. Decide which missing Python workflows are required for replacement. Exercise those contracts and failure paths on a detached, representative library.
2. Rehearse rollback and verify data integrity in the intended deployment environment. The scratch recovery test covers SQLite writer interruption and a restore to a fresh destination.
3. Obtain separate approval before connecting Aniara, installing a replacement, migrating a library or changing production defaults. Keep Python available for rollback.
