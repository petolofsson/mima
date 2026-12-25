# Mima compared with other local memory systems

This study measured the Python implementation. The [Rust migration checks](SETUP.md#rust-migration-checks) compare behavior and do not rerun this competition.

**Benchmark run on 21 December 2026** · Local development trials, Stockholm time

**Agents using Mima got all eight synthetic fixes right with the required
citations and passed all 80 tests across six adapted modules on their
first attempt.** Cognee and Hindsight matched both results.

Mima ranked the target decision first for **120 of 122 agent queries
(98.4%)**. Finding every rule for a task was harder. On our primary
retrieval measure, Graphiti led with 59 of 60 complete searches.
Mima and Cognee tied at 56, seven ahead of Markdown keyword search.

## Getting the first fix right

In two separate trials, agents saw the retrieved evidence without knowing
which system supplied it. They submitted one answer before seeing test
feedback.

| Local configuration | Synthetic fixes with correct citations | Adapted SDEBench modules fixed | Module tests passed |
| --- | ---: | ---: | ---: |
| **Mima** | **8/8** | **6/6** | **80/80** |
| Cognee LanceDB adapter | 8/8 | 6/6 | 80/80 |
| Hindsight chunks with RRF | 8/8 | 6/6 | 80/80 |
| Mem0 with local Qdrant | 8/8 | 4/6 | 69/80 |
| Graphiti with Relate | 7/8 | 6/6 | 80/80 |
| Markdown with BM25 | 5/8 | 6/6 | 80/80 |

Mima, Cognee and Hindsight passed every repair in both samples. On two
additional requests that lacked enough evidence to authorize a change,
agents using each configuration correctly left the code alone.

## Finding one decision

We searched for one target decision per bug report. Mima and Graphiti
tied for the most first-place hits on agent queries. For Mima, the two decisions that
missed first place both came second. When we used the original reports
as queries, Cognee was the only system to find every target in the top three.

| Local configuration | Agent query, first result | Agent query, top 3 | Original report, top 3 |
| --- | ---: | ---: | ---: |
| **Mima** | **120/122** | **122/122** | **58/61** |
| Graphiti with Relate | 120/122 | 122/122 | 57/61 |
| Cognee LanceDB adapter | 118/122 | 122/122 | 61/61 |
| Markdown with BM25 | 116/122 | 121/122 | 45/61 |
| Hindsight chunks with RRF | 102/122 | 118/122 | 53/61 |
| Mem0 with local Qdrant | 99/122 | 118/122 | 53/61 |

The 122 queries cover two agent phrasings for each of 61 report variants.
Those variants come from **28 underlying bugs**, so several searches
test the same issue. The table shows the original record order. Across
two reshuffles, Hindsight ranged from 102 to 105 first-place hits and
117 to 118 top-three hits including the original run.

## Finding all the required decisions

Each system searched the same 212 active decisions per project across
three synthetic projects. A separate writer turned 60 tickets into search
queries without seeing the answers. A search counted as complete only
when it returned **every required decision** within the stated limit.

| Local configuration | Complete in top 10 | Complete in top 3 | Required decisions in top 10 | Top 10 using the full ticket |
| --- | ---: | ---: | ---: | ---: |
| Graphiti with Relate | 59/60 | 52/60 | 107/108 | 58/60 |
| **Mima** | **56/60** | **40/60** | **104/108** | **55/60** |
| Cognee LanceDB adapter | 56/60 | 45/60 | 104/108 | 58/60 |
| Mem0 with local Qdrant | 54/60 | 42/60 | 102/108 | 57/60 |
| Markdown with BM25 | 49/60 | 39/60 | 97/108 | 49/60 |
| Hindsight chunks with RRF | 28/60 | 3/60 | 60/108 | 30/60 |

Graphiti led on complete searches in the top ten. Mima tied with Cognee and found all the
required decisions on seven more tasks than Markdown search. Three of
Mima’s four misses involved the same rule. The queries asked about
“export crate labels” and the rule used “crate stickers.”

Hindsight logged errors during the first run. Its top-ten score rose to
32/60 and 34/60 in two repeats with shuffled records. Treat that row
with caution.

These December 2026 development trials tested specific local setups.
The Markdown baseline used one file per decision. All systems received
the same active records, so the comparison leaves out how each handles
stale documents and conflicting history. The samples are too small to
establish an overall winner.

## Benchmark methods

We archived the development results on 22 December 2026. On 23 December
we rescored the saved results and repeated the 60 independently written queries
and their 60 full-ticket counterparts on Mima v1.0.0. The single-decision
and repair results come from the development trials. The peer systems
were last run on 21 December. Each table measures a separate outcome.

| Configuration | Version and scope |
| --- | --- |
| Mima | Local decision search with keyword and vector ranking. We repeated the 120 queries from the three synthetic projects on v1.0.0 and reproduced each top-three and top-ten coverage result. The repair results use the original development build. |
| Graphiti | graphiti-core 1.0.1 with relate-db 1.0.1, searching edges between the project and its choices |
| Cognee | 1.6.17 with LanceDB 0.39.0, searching whole records directly through the vector adapter |
| Mem0 | mem0ai 2.2.1 with qdrant-client 1.21.0 and inference disabled |
| Hindsight | hindsight-api-slim 1.4.0, chunk retrieval with reciprocal rank fusion and an injected encoder |
| Markdown | One file per choice and rationale, scored with BM25 using k1 = 1.2 and b = 0.75 |

We supplied the active decisions directly and used BGE Small English v1.5
where embeddings were supported. We skipped automated extraction,
supersession handling, hosted services and generative reranking.

- **Retrieval.** Each project contributed 20 tickets. We tested the
  independently written query and the full ticket separately, without
  retries. The 60 tickets required 108 decision references in total.
  Hindsight reported session retention errors on the initial run and a
  missing package warning despite the supplied encoder. Both shuffled
  repeats verified complete indexing.
- **Synthetic fixes.** Each repair required two rules. Seven blinded
  readers rotated across configurations, including a separate control
  with no records. Each reader saw each ticket once and received up to
  three results. A successful fix passed the behavior checks and cited
  the required records. Two additional tasks tested withholding a change.
- **Adapted SDEBench modules.** We reconstructed six amended modules and
  supplied only the first result for each ticket. Identical inputs shared
  a submission, giving 14 distinct submissions across 42 combinations
  including the control. The 80 checks included 21 existing tests, six
  bug reproductions and 53 hidden tests. This was a local adaptation.
  The figures are not official SDEBench scores.
