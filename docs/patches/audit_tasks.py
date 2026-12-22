"""Score frozen decision searches offline against a detached v6 snapshot. Print totals only."""

import argparse
import json
import os
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from audit_records import snapshot
from mima import graph, index
from compare_vectors import MODEL


def strings(values, *, unique=True):
    return (isinstance(values, list) and all(isinstance(s, str) and s.strip() for s in values)
            and (not unique or len(set(values)) == len(values)))


def search(db, active, project, query, limit):
    opts = dict(project=project, scope=None, tags=(), types=("decision",), limit=limit,
                semantic=[], displaced=[])
    hits = index.search(db, query, **opts)
    extra = index.decision_matches(db, query, hits, **opts)
    assert all(x["scope"] == "project:" + project for x in hits + extra)
    ids = {x["id"] for x in hits}
    pointers = {x["id"] for x in extra}
    assert all(active.get(k) == project for k in pointers)
    assert not ids & pointers and len(pointers) == len(extra) <= min(limit, 3)
    return hits, extra, ids, pointers


def recoverable(slots, missing):
    """Maximum distinct required IDs that fit, allowing reassignment across retries."""
    owners = {}

    def place(slot, visited):
        for key in slots[slot] & missing:
            if key in visited:
                continue
            visited.add(key)
            if key not in owners or place(owners[key], visited):
                owners[key] = slot
                return True
        return False

    for slot in range(len(slots)):
        place(slot, set())
    return len(owners)


def score(db, tasks, limit, *, baseline_limit=None, retry_limit=None, pool_limit=None):
    if retry_limit is not None and not 1 <= retry_limit <= 500:
        raise ValueError("Retry limit must be between 1 and 500")
    if pool_limit is not None and not 1 <= pool_limit <= 500:
        raise ValueError("Pool limit must be between 1 and 500")
    active = dict(db.execute("SELECT id, project_slug FROM decisions WHERE status='active'"))
    projects = Counter(active.values())
    opportunities = set()
    graded = Counter(fully_graded_tasks=0, unranked_candidates=0, unranked_applicable=0,
                     unranked_required=0, tasks_with_unranked_applicable=0, tasks_with_unranked_required=0)
    totals = Counter()
    for n, task in enumerate(tasks, 1):
        keys = {"project", "queries", "baseline_retries", "required", "related", "irrelevant", "linked"}
        if (not isinstance(task, dict) or task.keys() - keys
                or not isinstance(task.get("project"), str) or task["project"] not in projects or not task.get("queries")
                or "required" not in task
                or not all(strings(task.get(k, []), unique=k not in {"queries", "baseline_retries"})
                           for k in keys - {"project"})):
            raise ValueError(f"Invalid task {n}")
        baseline_queries = task["queries"]
        if "baseline_retries" in task:
            if baseline_limit is None:
                raise ValueError(f"Task {n} needs --baseline-limit to compare retry wording")
            if len(task["baseline_retries"]) != len(task["queries"]) - 1:
                raise ValueError(f"Task {n} needs one baseline wording per retry")
            baseline_queries = [task["queries"][0], *task["baseline_retries"]]
        project = task["project"]
        required, related, linked = (set(task.get(k, [])) for k in ("required", "related", "linked"))
        applicable = required | related
        irrelevant = set(task.get("irrelevant", []))
        judged = applicable | irrelevant
        if required & related or applicable & irrelevant or any(active.get(k) != project for k in judged | linked):
            raise ValueError(f"Overlapping relevance grades or invalid active IDs in task {n}")

        ranked, suggested, baseline = set(), [], set()
        pool, slots, all_slots = set(), [], []
        for attempt, query in enumerate(task["queries"]):
            depth = retry_limit if attempt and retry_limit is not None else limit
            hits, extra, ids, pointers = search(db, active, project, query, depth)
            if pool_limit is not None:
                _, _, wide, more = search(db, active, project, query, pool_limit)
                candidates = (wide | more) & active.keys()
                pool.update(candidates)
                slots.extend([candidates] * (min(depth, 3) - len(pointers)))
                # A deeper search can omit an existing suggestion. Keep it eligible
                # on its original query when measuring the replacement ceiling.
                all_slots.extend([candidates | pointers] * min(depth, 3))
            if baseline_limit is not None:
                _, _, before, added = search(db, active, project, baseline_queries[attempt], baseline_limit)
                baseline.update(required & (before | added))
            ranked.update(ids & active.keys())
            suggested.extend(pointers)
            if attempt == 0:
                first = ranked | pointers
                totals.update(dict(first_ranked=len(required & ranked), first_visible=len(required & first),
                                   first_complete=bool(required) and required <= first,
                                   first_joint_complete=len(required) > 1 and required <= first,
                                   first_reads=len(first), first_outside_reads=len(first - applicable),
                                   first_unjudged_reads=len(first - judged),
                                   first_suggestions=len(extra), first_applicable=len(applicable & pointers),
                                   first_unjudged_suggestions=len(pointers - judged)))
            totals["queries"] += 1
            totals["queries_without_suggestions"] += not extra
            totals["search_bytes"] += len(json.dumps([hits, extra], ensure_ascii=False).encode())

        # A suggestion can recur on retry or also appear in a ranked list.
        # Keep the appearance counts and measure what it added to this task.
        additions = set(suggested) - ranked
        visible = ranked | additions
        totals.update(dict(additions=len(additions), applicable_additions=len(additions & applicable),
                           unjudged_additions=len(additions - judged),
                           tasks_with_additions=bool(additions),
                           tasks_with_required_additions=bool(additions & required)))
        # Only exhaustive grades can tell us that no useful candidate remains.
        if len(judged) == projects[project]:
            available = applicable - ranked
            needed = required - ranked
            graded.update(dict(fully_graded_tasks=1, unranked_candidates=projects[project] - len(ranked),
                               unranked_applicable=len(available), unranked_required=len(needed),
                               tasks_with_unranked_applicable=bool(available),
                               tasks_with_unranked_required=bool(needed)))
            if available:
                opportunities.add(project)
        if pool_limit is not None:
            missing = required - visible
            possible = recoverable(slots, missing)
            reselected = len(required & ranked) + recoverable(all_slots, required - ranked)
            totals.update(dict(pool_candidates=len(pool - visible), pool_required=len(pool & missing),
                               pool_recoverable=possible,
                               pool_joint_complete=len(required) > 1 and possible == len(missing),
                               pool_reselected_candidates=len((pool | visible) - ranked),
                               pool_reselected_visible=reselected,
                               pool_reselected_joint_complete=len(required) > 1 and reselected == len(required)))
        if baseline_limit is not None:
            found = required & visible
            totals.update(dict(gained=len(found - baseline), lost=len(baseline - found),
                               newly_complete=found == required and baseline != required,
                               no_longer_complete=baseline == required and found != required))
        totals.update(dict(tasks=1, required=len(required), ranked=len(required & ranked),
                           visible=len(required & visible), positive=bool(required),
                           complete=bool(required) and required <= visible,
                           joint=len(required) > 1, joint_complete=len(required) > 1 and required <= visible,
                           suggestions=len(suggested), applicable=sum(k in applicable for k in suggested),
                           unjudged_suggestions=sum(k not in judged for k in suggested),
                           no_required=not required, no_required_with_suggestions=not required and bool(suggested),
                           linked=len(linked), linked_visible=len(linked & visible),
                           reads=len(visible), outside_reads=len(visible - applicable),
                           unjudged_reads=len(visible - judged),
                           calls=1 + len(task["queries"]) + len(visible)))
    if not totals:
        raise ValueError("No tasks supplied")
    totals.update(graded)
    totals["projects_with_unranked_applicable"] = len(opportunities)
    return totals


def offline_embeddings(local):
    if not local:
        return lambda texts: None
    from fastembed import TextEmbedding

    model = TextEmbedding(MODEL, threads=4, local_files_only=True)

    def embed(texts):
        inputs = [text[:graph.MAX_EMBED_CHARS] for text in texts]
        return MODEL, [graph.pack_vec(v.tolist()) for v in model.embed(inputs)]

    return embed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("tasks", type=Path, help="One JSON object per task per line")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--retry-limit", type=int, help="Override --limit after each task's first query")
    parser.add_argument("--pool-limit", type=int, help="Measure ceilings for adding or reselecting suggestions")
    parser.add_argument("--baseline-limit", type=int, help="Compare at this limit using baseline_retries when supplied")
    parser.add_argument("--local", action="store_true", help=f"Use cached {MODEL} with stored vectors")
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", MIMA_NO_EMBED="1", MIMA_NO_LISTEN="1")
    db = snapshot(args.snapshot)
    db.execute("PRAGMA query_only=ON")
    with args.tasks.open(encoding="utf-8") as lines, patch.object(graph, "embed_texts", offline_embeddings(args.local)):
        counts = score(db, (json.loads(line) for line in lines), args.limit,
                       baseline_limit=args.baseline_limit, retry_limit=args.retry_limit, pool_limit=args.pool_limit)
        print(json.dumps(counts, indent=2))
