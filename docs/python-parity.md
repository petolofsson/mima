# Python and Rust compatibility review

On 2026-12-23 we compared Python v1.1.0 (`legacy/python`, `73e0ad4`) with Rust `34cdd49` plus the hosted embedding batch fix. We repeated the checks after fixing the six regressions below. This review updates the [trial inventory](compatibility.md) for the [native deployment](deployment.md).

## Results after the fixes

All 274 paired searches returned the same ordered IDs as Python. The replay measures agreement. It cannot establish that either implementation recommends the correct action.

| Case | Observed behavior in the corrected Rust build |
| --- | --- |
| Zero vectors | The hosted decoder rejected an all-zero vector in a batch. A provider returning only zero vectors could not replace the existing provider. |
| Damaged index | A full rebuild restored the missing section, replaced the stale decision text and produced all three vectors. A separate offline test preserved unchanged vectors. |
| Missing credentials | Decision writes and incremental repair succeeded offline. Lexical duplicate checks remained active. An explicit provider change still required a successful probe and complete vectors. |
| Summaries | Search included the answer summary and its source. After review, search and repeated requests used the corrected summary. |
| Replacements | The CLI and MCP returned `possible_replacement` with ranked, project-scoped evidence in `details.similar_active_decisions`. |
| Empty scope | The loopback server received no query for an empty project. |

The [engine tests](../crates/mima-core/src/engine.rs) cover repair, offline writes, summaries, request grouping and rollback. See also the [hosted adapter tests](../crates/mima-core/src/hosted.rs) and [MCP scope tests](../crates/mima-mcp/tests/scope.rs).

## Regressions before the fixes

The examples describe the initial comparison. Each used a disposable library. We edited SQLite directly only to damage test fixtures deliberately.

### 1. A provider switch can succeed with unusable vectors

A loopback OpenAI-compatible endpoint returned an indexed `[0, 0]` for every input, including the provider check. Python rejected the switch and rolled it back. Rust reported success and stored two vectors. A zero vector has no defined cosine similarity.

Compare Python `graph.embed_for` with Rust [decode_vector](../crates/mima-core/src/hosted.rs). The original Rust check covered empty and nonfinite values only.

### 2. A full reindex can leave search data incomplete

In a fixture with one decision and one reviewed report, delete the section's graph node and replace the decision's full-text body with a sentinel. Keep the original decision and report intact. Run `library reindex --all` with a working test provider.

| Result | Python | Rust |
| --- | ---: | ---: |
| Command succeeded | Yes | Yes |
| Section nodes after rebuild | 1 | 0 |
| Stale full-text entries remaining | 0 | 1 |
| Vectors after rebuild | 3 | 2 |

Python `maintenance._rebuild` indexes the source records again. Its incremental path also calls `graph.backfill_sections` for missing children of embedded reports. The original Rust [rebuild_with](../crates/mima-core/src/engine.rs) used derived search text from existing graph nodes. It could refresh a missing vector but skipped absent nodes. The revised implementation first [repairs the indexes](../crates/mima-core/src/research.rs) from the source records.

### 3. Missing credentials can block recording a decision

With a saved Gemini provider, no key and no usable existing vectors, add an unrelated decision without specifying a replacement. Python saved it. Rust failed before the write. Incremental reindex with gaps also succeeded with a warning in Python and failed in Rust. With no gaps, Rust's incremental run succeeded.

Compare Python `decisions.similar_active` and `graph.embed_for` with Rust [Engine::decide](../crates/mima-core/src/engine.rs). The original Rust code tried to embed the choice before checking for prior decisions.

### 4. Search drops report summaries

Import a report containing `Mima-Summary`, search for a word in the body and repeat the original question with `ask --no-copy`. Repeat after reviewing the report with a corrected summary. Python returned `summary` and `summary_source` in both search results and used the current summary in `researched_before`. Rust omitted both search fields and returned a null summary in the repeated request. The stored report remained readable.

Compare Python `index._hydrate` with Rust [full](../crates/mima-core/src/views.rs) and [researched](../crates/mima-core/src/research.rs). Check both summary sources and evidence framing in CLI and MCP responses. An ID-only assertion misses this loss of context.

### 5. Possible replacements lose structured evidence

Add `Analytics: prefer SQLite` followed by `Analytics: prefer Postgres` in one project. Both implementations stopped the second write. Python returned `possible_replacement` and ranked candidates in `details.similar_active_decisions`. Rust returned `conflict` with one ID in the message. An agent needs another lookup to compare the candidates.

Compare Python `decisions.py` with Rust [ensure_distinct](../crates/mima-core/src/store.rs) and [failure](../crates/mima-mcp/src/lib.rs). Verify the response with multiple active candidates and a similar decision in another project.

### 6. Empty searches can still cause a hosted request

Configure a working loopback provider in a populated library and search for a nonempty term in a project with no entries. Both commands succeeded. Python made zero embedding requests. Rust made one. Python `graph.vector_scores` first checks for eligible stored vectors. Rust [search_inner](../crates/mima-core/src/engine.rs) originally embedded the query before ranking and filtering. With a hosted provider this can send query text and incur latency even when semantic retrieval cannot contribute.

## Hosted reindex fix and checks

The original Rust loop sent each graph node separately. The [engine](../crates/mima-core/src/engine.rs) now groups each report with its sections in offset order and groups decisions by project. Hosted batches contain at most 32 inputs. Local inference remains per text. The [adapter](../crates/mima-core/src/hosted.rs) allows 15 seconds for multi-input Gemini requests and four seconds for single inputs. It checks response counts, restores indexed response order and reports HTTP status or timeout without including credentials, input text or response bodies.

A generated library with 2,887 nodes took 287 requests including the probe. The previous loop would have issued 2,888. A scratch build redirected Gemini to a loopback server. A simulated HTTP 429 on request 275 left metadata, nodes and edges unchanged. The successful run matched every vector to its intended input. The unmodified release binary also passed against a compatible endpoint returning indexed results in reverse order. Both successful runs passed SQLite integrity checks. These tests establish request grouping and rollback behavior. They do not measure Google latency, quota, billing or the cause of an earlier client error.

One Python SQLite connection stayed open while another process rewrote the synthetic full-text indexes. Its first `PRAGMA integrity_check` reported missing FTS5 blobs. A new connection passed immediately. Both connections returned all 1,924 section matches and 715 decision matches, then passed SQLite and both FTS5 integrity checks. Reopen the database to confirm a failure after another process rebuilds the indexes.

## Coverage by source area

The inventory covers all 35 Python modules under `src/mima`. Inspect the baseline with `git show 73e0ad4:src/mima/<module>.py`. Rust filenames below refer to [core](../crates/mima-core/src/), [CLI](../crates/mima-cli/src/) and [MCP](../crates/mima-mcp/src/). The mapping describes responsibilities. It does not imply line-by-line equivalence.

| Python modules | Rust code | Compatibility notes |
| --- | --- | --- |
| `__init__`, `__main__`, `cli`, `cli_common`, `cli_admin`, `cli_capture`, `cli_decision`, `cli_lookup`, `demo` | CLI `main.rs`, `lib.rs`, `installed.rs`, `public.rs` | All 21 CLI command paths and long options accounted for. `ask --input` is a hidden alias. Python imports and the Python demo have no native entry point. |
| `config`, `db`, `maintenance` | CLI `installed.rs`, core `lib.rs`, `schema.sql`, `maintenance.rs`, `engine.rs` | Schema SQL matches after trimming. Rust targets schema 6, requires explicit initialization and defaults to keyword mode. Python can migrate older schemas and auto-select local inference. |
| `projects`, `agent` | `projects.rs`, `routine.txt` | Managed agent block matched exactly. Rust required a library even for `setup agent --print`. Scope and cross-project rejection checks passed. |
| `clipboard`, `listener`, `ingest`, `markers`, `research` | `capture.rs`, `research.rs`, CLI `installed.rs` | Import, review and repeated requests exercised. Interactive desktop behavior and clipboard fallbacks remain unverified. |
| `decisions`, `trace` | `store.rs`, `status.rs`, `verification.rs` | Supersession, readback and verification exercised. Command execution stays CLI-only. Human Mermaid output now includes evidence framing. Use the JSON Mermaid field for rendering. |
| `graph`, `providers` | `engine.rs`, `hosted.rs`, `local.rs` | See the provider and repair findings above. Local vector and ranking comparisons passed. |
| `index`, `query`, `ranking`, `lookup`, `matches`, `views` | `retrieval.rs`, `leads.rs`, `views.rs`, `store.rs`, `research.rs` | Order, history and leads matched on the tested cases. See the summary fix above. |
| `mcp` | MCP `lib.rs`, `tools.json` | Same seven tool names. Server identifies as `mima-rs`. Scope schemas differ on `mima_next`, `mima_read` and `mima_decision`. Rust rejected an unscoped project decision read outside Git that Python allowed. Supply linked `cwd`. |
| `errors`, `responses`, `framing`, `util`, `diagnostics` | Core `lib.rs`, `views.rs`, `engine.rs`, CLI `installed.rs`, MCP `lib.rs` | Evidence framing remains. Human layout, debug events, warning fields, exit codes and error payloads differ. For example, `--json search a --limit -1` produced a JSON validation error in Python and a parser error on stderr in Rust. |

Other operational differences matter for rollback. Rust refuses immutable fallback with a nonempty write-ahead log. Installed restore expects an existing destination and a stopped listener. Keep these safeguards in mind when following Python-era recovery instructions. A literal tilde in a configured database path can resolve differently. Use an absolute path.

## Test evidence and limits

| Check | Result |
| --- | --- |
| Python reference suite | 343 passed |
| Rust workspace, default and all features | 33 passed in each configuration (the clipboard test also runs in a child process). The ignored loopback transport test also passed separately. |
| [Differential ranking](../tests/differential.py) | 480 pages and 3,969 hits matched order and categories within numeric tolerance of 1e-12. Database bytes stayed unchanged. |
| [Choice responses](../tests/responses.py) and [additional probes](../tests/probe.py) | 100 matching sets of items, history and decision matches. Another 120 keyword and 120 hybrid pages matched primary IDs, history and ordered leads. |
| [Local BGE](../tests/local.py) | Seven 384-component vectors differed by at most 2.06e-7 per component. All 32 ordered top tens matched. |
| [Recovery](../tests/recovery.py) and [interoperability](../tests/interop.py) | Writer contention, interrupted commit, restore, readback, provider rollback, stdio and scope cases passed. |
| [Acceptance replay](../tests/acceptance/replay.sh) | 91 tests passed. Zero differences across 274 paired searches. |

A separate exploratory harness redirected Python's CLI test helper to the Rust executable. Before the fixes, 215 passed, 123 failed and five had setup errors. After the fixes, 219 passed, 119 failed and five had setup errors. Only 245 exercised the redirected helper. Python mocks for embeddings, clipboard access, clocks and concurrency do not automatically affect a separate Rust process. Other assertions assume Python initialization, text formatting or exit codes. The totals cannot be interpreted as a regression count or a Rust pass rate. The six findings above were reproduced separately through public commands with controlled fixtures.

See [acceptance](acceptance.md) for the maintained checks. The extra loopback and damaged-library experiments were local probes. Real hosted services, desktop integrations, every JSON field and all platform-specific behavior remain outside the verified coverage.
