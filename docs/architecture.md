# How Mima retrieves decisions

The CLI loads the `mima` package. Start in `src/mima/lookup.py`
for a search request or `src/mima/ranking.py` for one candidate's position.
There is one production ranking algorithm.

## Trace one search

Run from a linked repository. Use a disposable library for development.

```sh
MIMA_DEBUG=1 mima search "queue retries" --choices --json
```

The normal answer goes to stdout. Mima writes one JSON object per debug
event to stderr. For MCP, set the variable on the server process at launch.
Events stay outside the tool response. Leave it unset for normal operation.
Tracing reuses the scores from the current search and makes no extra model
calls. Mima does not save a trace in the library.

| Symptom | Inspect | What to check |
| --- | --- | --- |
| Missing semantic results | `embedding.skipped`, `embedding.error`, `embedding.batch` | Stored vectors in scope, provider conflicts, local load or encoding errors, model compatibility |
| Missing record | `search.page` | Keyword rows, positive vector scores, candidate count and page limit |
| Unexpected order | `search.candidate` | Match coverage, tier, keyword and vector ranks, RRF, position and status |
| Additional evidence | `search.evidence` | Counts of decision leads and original source matches before presentation |

For example, a candidate with `partial=true` follows a full match even if
its fusion score is higher. A null position with `tier_cap` means the
candidate was skipped to make room for higher tiers. `limit` means the
page filled before the candidate was selected. A null `rrf` means fusion
didn't run. Events follow candidate collection order. Use `position` for
the resulting order.

The trace covers candidates admitted to ranking. A missing ID can also
mean the record was outside the scope, filters or candidate limits.
Positions precede presentation. In particular, `--choices` separates
superseded records from active decisions. Supplemental leads are separate
from the page and require checking the underlying records.

Debug events include local record IDs and scores. Treat them as private.
Keep queries, document text, credentials, endpoints, file paths and raw
exception messages out of event fields. Other software, including optional
model libraries, can also write to stderr. Review any log before sharing it.

## Where to make a change

| Responsibility | Module |
| --- | --- |
| CLI registration and common options, output and prompts | `cli.py`, `cli_common.py` |
| CLI capture, decisions, lookup and maintenance | `cli_capture.py`, `cli_decision.py`, `cli_lookup.py`, `cli_admin.py` |
| MCP request handling and JSON framing | `mcp.py`, `responses.py`, `framing.py` |
| Project resolution and the search transaction | `projects.py`, `lookup.py` |
| Vocabulary, scope filters, tiers and full-text queries | `query.py` |
| Candidate collection, fusion, caps and partial-page leads | `ranking.py` |
| Search index maintenance, record hydration and original sources | `index.py` |
| Supplemental decision matches and compact output | `matches.py`, `views.py` |
| Provider selection, request construction, local model cache | `providers.py` |
| Stored vectors, batch validation, sections and similarity | `graph.py` |
| Connection, migrations, backup, restore and reindex | `db.py`, `maintenance.py` |
| Opt-in event output | `diagnostics.py` |

CLI and MCP search call `lookup.search` with a caller-owned connection.
MCP passes the repository directory explicitly. The other six MCP tools
use the in-process CLI bridge. Command-backed verification stays CLI-only.
Keep validation, ranking and evidence assembly in shared code. Resolve
the project before starting the read transaction. Use one snapshot for
ranking, supersession, links and supplemental matches. Preserve warnings
and untrusted evidence labels through both interfaces.

### Ordering rules

1. Apply scope and filters. SQLite returns up to the requested limit of
   lexical hits. Complete term matches come first, then tier, lower BM25,
   newest date and item key. The keyword rank reflects that entire order.
   An empty query browses by tier, date and key.
2. When compatible positive vector scores exist, rank them by descending
   weighted similarity. Consider up to one page of additional vector
   candidates under the same filters. Vector-only rows are partial matches.
3. Sort by full before partial, then ascending tier, descending reciprocal
   rank fusion (RRF) and ascending BM25, with stable ties. Each available
   one-based rank contributes `1 / (60 + rank)`. A missing rank contributes
   zero. Active decisions are tier 1, findings tier 2, requests and
   unreviewed reports tier 3. Superseded decisions and reports cited only
   by inactive decisions are tier 4.
4. On fused pages with a limit of at least three and at least
   `floor(limit / 2)` candidates in tiers 1 and 2, select at most
   `max(2, floor(limit / 2))` candidates from tiers 3 and 4 combined.
   Without vector scores the original SQL page stands.
5. Hydrate only the selected rows. On all-partial fused pages, reuse the
   original ranks and scores to check for additional evidence. Keep these
   leads out of the ranked order.

### Adding or diagnosing a provider

A resolved provider accepts a batch of clipped strings and returns a model
identifier and packed vectors, or `None` on failure. Bind provider-specific
configuration in `providers.py`. Keep SQLite and presentation outside the
adapter. Honor the disable flag first and preserve the saved provider.
Conflicts cannot redirect content. Libraries without a saved selection keep
legacy environment resolution. See [provider settings](reference.md#embedding-providers).

Run `uv run pytest tests/test_architecture.py tests/test_embedding_setup.py`
for focused checks and `uv run pytest` for the whole suite. Test model
failures with doubles. Compare both ordered IDs and complete JSON responses
on scratch data. Keep experimental rankers in the offline replay scripts.


## What we learned from other projects

We evaluated the following ideas in local development trials. They help
explain the design of Mima. These observations measure changes to Mima
on particular tasks and cannot establish a ranking of the projects.

### Ranking experiments

[Graphiti’s reciprocal ranking](https://github.com/getzep/graphiti/blob/v1.0.1/graphiti_core/search/search_utils.py#L214-L233)
prompted us to test a larger reward for first place. Mima adds
`1 / (60 + rank)` for each available keyword and vector rank within a
match group. This favors a decision that appears in both lists. A steeper
discount helped some broad queries but displaced required rules on other
tasks. We kept the same formula across projects.

### Candidate depth

[Mem0’s search](https://github.com/mem0ai/mem0/blob/01e71093f862b7a76d83384433f7be3a955da06e/mem0/memory/main.py#L1642-L1701)
led us to try collecting more candidates before ranking. Some missing
records entered the larger pool but still failed to reach the first page.
Mima keeps keyword results eligible even when a decision has no vector.
This matters during an index rebuild or when an embedding provider fails.

### Source references

[Cognee’s scoped retrieval](https://github.com/topoteretes/cognee/blob/8754cb17410b89b58ff6ce70dd7d04664130fca5/cognee/modules/retrieval/utils/scoped_chunk_search.py#L27-L94)
and [citation handling](https://github.com/topoteretes/cognee/blob/8754cb17410b89b58ff6ce70dd7d04664130fca5/cognee/modules/retrieval/hybrid/references.py#L23-L43)
informed our checks for project boundaries and source consistency.
Mima filters eligible records before limiting semantic matches and
keeps source IDs with the passages they identify. An agent may discuss
an exception to explain why it does not apply. Inferring citations from
word overlap can give that exception undue weight, so citations remain
explicit.
