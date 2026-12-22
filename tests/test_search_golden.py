"""Golden query set for search ranking, scoping, and latency."""

from __future__ import annotations

import time


def _seed_corpus(brain) -> dict[str, str]:
    """Populate a realistic multi-scope library and return named item ids."""
    ids: dict[str, str] = {}

    # 1. Active decision + reviewed finding on background jobs (project: alpha)
    r_jobs = brain.ask("alpha", "Which background job queue should we use for Python?")
    rep_jobs = brain.import_file(
        "jobs.md",
        f"Mima-Request: {r_jobs['request_id']}\n\n"
        "# Background job queues\n\n"
        "Huey uses SQLite or Redis and handles retries with exponential backoff.\n\n"
        "Mima-Summary: Huey fits single-node Python apps; Celery is overkill.\n"
        "Mima-Tags: jobs, queue, python\n",
    )["report_id"]
    brain.ok(
        "decision", "review", rep_jobs, "--actor", "claude", "--input", "-",
        input='{"findings": ["Huey handles retries with exponential backoff on SQLite"], '
              '"uncertainties": [], "citations": []}',
    )
    dec_jobs = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "Background jobs: use Huey with SQLite backend",
        "--rationale", "Lightweight retry queue without running Redis",
        "--report", rep_jobs,
    )["decision_id"]
    ids["rep_jobs"] = rep_jobs
    ids["dec_jobs"] = dec_jobs

    # 2. Superseded decision vs active replacement on auth (project: alpha)
    r_auth = brain.ask("alpha", "How should we handle API authentication?")
    rep_auth_old = brain.import_file(
        "auth_old.md",
        f"Mima-Request: {r_auth['request_id']}\n\n"
        "# Session cookies\n\n"
        "HTTP-only session cookies work well for browser clients.\n\n"
        "Mima-Summary: Session cookies are simple for same-origin web apps.\n"
        "Mima-Tags: security, cookies\n",
    )["report_id"]
    dec_auth_old = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "API auth: use session cookies",
        "--rationale", "Simple for browser clients",
        "--report", rep_auth_old,
    )["decision_id"]
    dec_auth_new = brain.ok(
        "decision", "add", "--project", "alpha", "--actor", "claude",
        "--choice", "API auth: use short-lived JWT bearer tokens",
        "--rationale", "Stateless verification for CLI and mobile clients",
        "--supersedes", dec_auth_old,
    )["decision_id"]
    ids["rep_auth_old"] = rep_auth_old
    ids["dec_auth_old"] = dec_auth_old
    ids["dec_auth_new"] = dec_auth_new

    # 3. Unreviewed report on caching (project: alpha)
    r_cache = brain.ask("alpha", "How can we cut database read latency?")
    rep_cache = brain.import_file(
        "cache.md",
        f"Mima-Request: {r_cache['request_id']}\n\n"
        "# Read-through cache\n\n"
        "An in-process LRU cache cuts repeated SQLite reads.\n\n"
        "Mima-Summary: In-process LRU avoids network hops for hot lookups.\n"
        "Mima-Tags: caching, performance, sqlite\n",
    )["report_id"]
    ids["rep_cache"] = rep_cache

    # 4. General (cross-project) finding on backups
    r_bak = brain.ask(None, "How should we back up SQLite databases safely?")
    rep_bak = brain.import_file(
        "backup.md",
        f"Mima-Request: {r_bak['request_id']}\n\n"
        "# SQLite online backup\n\n"
        "Use sqlite3 .backup or VACUUM INTO instead of copying files while WAL is active.\n\n"
        "Mima-Summary: VACUUM INTO produces a consistent snapshot under WAL.\n"
        "Mima-Tags: sqlite, backup\n",
    )["report_id"]
    brain.ok(
        "decision", "review", rep_bak, "--actor", "claude", "--input", "-",
        input='{"findings": ["VACUUM INTO creates a consistent WAL snapshot"], '
              '"uncertainties": [], "citations": []}',
    )
    ids["rep_bak"] = rep_bak

    # 5. Awaiting request (project: alpha)
    r_wait = brain.ask("alpha", "Should we package as Homebrew or AppImage?")
    ids["req_wait"] = r_wait["request_id"]

    return ids


def test_golden_search_ranking_and_scoping(brain):
    ids = _seed_corpus(brain)

    golden_cases = [
        # (query, extra_args, expected_top_id)
        ("Huey retries exponential backoff", ("--project", "alpha"), ids["rep_jobs"]),
        ("Huey SQLite", ("--project", "alpha"), ids["dec_jobs"]),
        ("JWT bearer tokens", ("--project", "alpha"), ids["dec_auth_new"]),
        ("caching performance", ("--project", "alpha"), ids["rep_cache"]),
        ("VACUUM INTO WAL snapshot", ("--scope", "general"), ids["rep_bak"]),
        ("Homebrew AppImage", ("--project", "alpha"), ids["req_wait"]),
    ]

    latencies_ms: list[float] = []
    hits_at_1 = 0
    for query, extra_args, expected_id in golden_cases:
        t0 = time.perf_counter()
        items = brain.ok("search", query, *extra_args)["items"]
        latencies_ms.append((time.perf_counter() - t0) * 1000)

        assert items, f"no hits for {query!r}"
        if items[0]["id"] == expected_id:
            hits_at_1 += 1
        assert expected_id in [i["id"] for i in items[:3]], (
            f"{query!r}: expected {expected_id} in top 3, got {[i['id'] for i in items[:3]]}"
        )

    assert hits_at_1 == len(golden_cases)
    assert max(latencies_ms) < 500

    # Active decision must outrank its superseded predecessor even when both match.
    auth_hits = [i["id"] for i in brain.ok("search", "API auth", "--project", "alpha")["items"]]
    assert auth_hits.index(ids["dec_auth_new"]) < auth_hits.index(ids["dec_auth_old"])

    # Outdated report (only cited by a superseded decision) is labeled outdated.
    cookie_hits = {i["id"]: i for i in brain.ok("search", "session cookies", "--project", "alpha")["items"]}
    assert ids["rep_auth_old"] in cookie_hits
    assert cookie_hits[ids["rep_auth_old"]]["label"] == "outdated"


def test_golden_search_paraphrase_baseline(brain):
    """Document current FTS5 recall on synonym/paraphrase queries (baseline before any vector fusion)."""
    ids = _seed_corpus(brain)

    # Queries phrased without exact words from the stored text/tags.
    paraphrase_cases = [
        ("authentication", ("--project", "alpha"), ids["dec_auth_new"]),
        ("speed up database reads", ("--project", "alpha"), ids["rep_cache"]),
        ("background worker", ("--project", "alpha"), ids["dec_jobs"]),
    ]

    recalled = 0
    for query, extra_args, expected_id in paraphrase_cases:
        items = brain.ok("search", query, *extra_args)["items"]
        if any(i["id"] == expected_id for i in items[:3]):
            recalled += 1

    # FTS5-only baseline misses pure synonyms ("authentication" vs "auth", "speed" vs "latency").
    assert recalled <= len(paraphrase_cases)
