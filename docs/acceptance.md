# Rust review and acceptance, 2026-12-23

**The tested core passed phases 8 and 9 on disposable libraries.** The later [native deployment](deployment.md) supersedes this trial for local use. The [compatibility inventory and migration prerequisites](compatibility.md) describe what remains outside this result.

## Phase 8 · Independent review

Independent reviewers reproduced failures in storage, project isolation and retrieval. They repeated their checks after corrections.

- A leftover SQLite write-ahead log could change what a restored database contained after validation. Restore now rejects orphan sidecars. The test assumes a private directory where another actor cannot inject files during restore.
- A search index entry could refer to another project's source. Source scope is checked before returning evidence. Git roots with invalid UTF-8 could also collapse to the same lossy path. Ambiguous roots are rejected.
- Supplemental matches missed test identifiers in rationales, verification note excerpts and report text before the first heading. Review also exposed missing complementary evidence and false positives from stopwords and malformed paths. The final reviewer repeated 21 disposable comparisons. General reports deliberately omit private replacement titles.

The Linux recovery test raced eight replacements and observed one winner. A reader saw the prior state during contention. A separate test killed a writer blocked at commit, reopened the library and checked search. A backup restored the earlier state at a fresh path. These checks cover process interruption. Power loss and rollback on a deployed library remain untested.

### Reference regression checks

The replay intercepted 274 searches in 91 Python tests. The first candidate differed on 8 of 242 ordinary searches. Adding synthetic similarity scores from the reference tests exposed another 5 differences in 32 searches. Corrections covered literal fields versus pasted identifiers, stopwords and which supplemental decisions a long question supports.

The revised implementation matched all 274 ordered ID comparisons across primary results, superseded records, source matches and decision matches. The 32 synthetic cases exercise ranking with supplied scores. They provide no evidence about encoder quality. These tests guided fixes and count as regression checks only.

## Phase 9 · Independent decision tasks

Each round used a separate author, two fresh readers, two fictional projects with conflicting rules and eight tasks. Each reader answered all eight. Reader A used Rust on the first project and Python on the second. Reader B had the reverse assignment. Both used identical copies of a locally indexed database. Readers received numbered tasks and a common interface. Backend assignments and answer keys were withheld, though differences in response fields could reveal the backend.

| Round | Engine | Correct actions with evidence | Correct abstentions | Mean calls | Mean response characters |
| --- | --- | ---: | ---: | ---: | ---: |
| First candidate, 10 records | Rust | 6/6 | 2/2 | 4.000 | 3,102 |
| First candidate, 10 records | Python | 6/6 | 2/2 | 4.125 | 3,770 |
| Revised candidate, 16 records | Rust | 6/6 | 2/2 | 4.625 | 4,081 |
| Revised candidate, 16 records | Python | 6/6 | 2/2 | 5.000 | 5,006 |

An initial attempt was discarded because the wrapper passed an unsupported project flag to Python read and exposed the backend. The corrected wrapper validates project membership before read and adapts the flags. Fresh readers restarted the first round.

I graded recommendations and cited decision IDs against the authored answers. The score script separately checks required reads, project membership of read IDs and trust markers where exposed. Python read lacks that marker. Each next, search or read counts once, including calls inside loops. Characters measure compact JSON output, excluding prompts and reasoning. They are a proxy for context use.

In the revised round both readers distinguished an immediate local rebuild from a verification-only failure. Both combined offline rebuild rules with the archive timestamp requirement. Both declined to infer a cache lifetime from a log policy or vice versa. Rust took 3 to 6 calls per task and Python took 3 to 9.

These small samples measure recommendations, with repeated exposure to each project. They cannot establish superiority, production accuracy or successful code changes. Keep the two revisions separate. Both task sets are now regression material. Use fresh authors, tasks and readers for another independent assessment.

## Reproduction

Python reference commit was `54d55722c1c484150e6ebe0ae5b4a6fdc02aee6a`. The two Rust release executable SHA-256 values in order were

```
ba3bc35dff61986f808cc4d434c2d7c85148c8af051a74d6ad4ad6398bdb200a
3918ee81da65b4225182f1af624e7fae10e072406507af8ecfc1fead61b60e61
```

Follow the [environment setup](compatibility.md#repeat-the-checks) in a fresh workspace. Set BASE to the Python reference interpreter with pytest. The commands below run the replay and prepare the second fixture with the current binary.

```sh
bash tests/acceptance/replay.sh
export MIMA_TRIAL=second
"$PY" tests/acceptance/trial.py prepare
```

Give each reader only their task sheet under target/tmp/second-trial and access to their own wrapper calls. For example, reader A can use

```sh
"$PY" tests/acceptance/trial.py A 1 next
"$PY" tests/acceptance/trial.py A 1 search 'corrupt cache'
"$PY" tests/acceptance/trial.py A 1 read "$DECISION_ID"
```

After both readers finish, run `"$PY" tests/acceptance/score.py` and independently compare their answers with tests/acceptance/second.json. Set MIMA_TRIAL=tasks for the earlier fixture in target/tmp/acceptance. Repeating a fixture with a different binary or reader produces a new observation.
