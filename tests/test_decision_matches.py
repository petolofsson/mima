"""Scoped pointers to decisions just outside the ranked results."""

import json

import pytest

from mima import mcp


def decide(brain, choice, why="no change", excluded="none", *reports, project="demo", supersedes="none"):
    args = [arg for rep in reports for arg in ("--report", rep)]
    return brain.ok("decision", "add", "--project", project, "--choice", choice, "--rationale", why,
                    "--rules-out", excluded, "--supersedes", supersedes, *args)


def report(brain, question):
    req = brain.ask(None, question)
    return brain.import_file("answer.md", brain.report_text(req["marker_line"], "## Analysis\nReview me"))["report_id"]


@pytest.mark.parametrize("field", ["choice", "rationale", "rules_out", "question"])
def test_scoped_field_pointer_outside_primary_hits(brain, field):
    phrase = "rotating glaciers"
    req = report(brain, phrase if field == "question" else "How should we store files?")
    target = decide(brain, "Cache: " + (phrase if field == "choice" else "offline"),
                    phrase if field == "rationale" else "quiet", phrase if field == "rules_out" else "none", req)
    # Force the top position with a subject tag.
    first = decide(brain, "Rotating glaciers: rotating glaciers", phrase)
    decide(brain, "Other: rotating glaciers", project="other")
    old = decide(brain, "Old policy: rotating glaciers")
    decide(brain, "New policy: moved", supersedes=old["decision_id"])
    decide(brain, "Split: rotating", "glaciers")
    decide(brain, "Questions: separate", "quiet", "none", report(brain, "rotating"), report(brain, "glaciers"))
    args = ("search", "rotate glacier", "--project", "demo", "--limit", "1", "--type", "decision")
    result = brain.ok(*args)
    assert result["count"] == 1 and result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit == {"id": target["decision_id"], "scope": "project:demo", "trust": "owner_record",
                   "choice": target["choice"], "matched_field": field}
    assert hit["id"] in brain.run(*args).stdout
    assert brain.ok(*args, "--compact")["decision_matches"] == [hit]
    assert brain.ok(*args, "--choices")["decision_matches"] == [
        {k: hit[k] for k in ("scope", "id", "choice")}
    ]
    assert "decision_matches" not in brain.ok(*args, "--tag", "rotating-glaciers")
    assert "decision_matches" not in brain.ok(*args, "--limit", "20")
    assert "decision_matches" not in brain.ok("search", "glacier", "--type", "finding", "--limit", "1")
    reply = mcp._call_tool("mima_search", dict(query=args[1], types=["decision"], limit=1, project="demo"),
                           db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result


def test_shared_evidence_and_unreviewed_citations(brain):
    rep = report(brain, "What should we keep?")
    brain.ok("decision", "review", rep, "--draft", "--finding", "Provisional")
    a = decide(brain, "Backup: daily", "cheap", "none", rep)
    assert a["evidence"]["unreviewed_reports"] == [rep]
    b = decide(brain, "Retention: 30 days", "policy", "none", rep)
    decide(brain, "Another: secret", "why", "none", rep, project="other")
    old = decide(brain, "Legacy: copy", "legacy", "none", rep)
    decide(brain, "Legacy: expire", supersedes=old["decision_id"])
    for reviewed in (False, True):
        read = brain.ok("read", a["decision_id"])
        assert read["shared_evidence_decisions"] == [{"id": b["decision_id"], "choice": b["choice"]}]
        hit = brain.ok("search", "daily", "--project", "demo", "--compact")["items"][0]
        for data in (read["evidence"], hit["source_pointers"]):
            assert data.get("unreviewed_reports") == (None if reviewed else [rep])
        if not reviewed:
            brain.ok("decision", "review", rep, "--finding", "Checked")


def test_partial_title_requires_distinctive_uncovered_term(brain):
    first = decide(brain, "Archive: archive cleanup queue")
    target = decide(brain, "Queue: recovery guard")
    decide(brain, "Other: queue recovery", project="other")
    old = decide(brain, "Legacy: queue recovery")
    decide(brain, "Replacement: moved", supersedes=old["decision_id"])
    args = ("--limit", "1", "--type", "decision", "--project", "demo")
    query = "archive cleanup queue recovery"
    result = brain.ok("search", query, *args)
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched"] == "some words"
    for q in ("archive cleanup recovery", "archive cleanup queue", "archive queue"):
        assert "decision_matches" not in brain.ok("search", q, *args)
    assert "decision_matches" not in brain.ok("search", query, *args, "--tag", "archive")
    for n in range(3):
        decide(brain, f"Topic{n}: recovery plan")
    assert "decision_matches" not in brain.ok("search", query, *args)


def test_distinctive_combination_even_when_each_word_is_visible(brain):
    # All words appear across the two visible choices. Only one title covers the
    # last three query terms together.
    primary = decide(brain, "Archive cleanup: archive queue", "archive cleanup queue recovery")
    target = decide(brain, "Cleanup: queue recovery")
    decide(brain, "Recovery: archive", "archive cleanup queue recovery")
    args = ("search", "archive cleanup queue recovery", "--limit", "2", "--project", "demo")
    result = brain.ok(*args)
    assert primary["decision_id"] in {i["id"] for i in result["items"]}
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched"] == "some words"


def test_interleaved_topics_and_ambiguous_leading_phrases(brain):
    # Both visible choices cover the primary topic. The other topic has
    # more than one governing decision and its terms are interleaved.
    for n in range(3):
        decide(brain, f"Parcel weight: courier embargo {n}", "parcel size weight courier embargo policy")
    related = [decide(brain, f"Size policy embargo: {ending}")["decision_id"]
               for ending in ("apply to parcels", "retain the lock")]
    decide(brain, "Size policy embargo: other", project="other")
    result = brain.ok("search", "parcel size weight policy courier embargo", "--limit", "3", "--project", "demo")
    hits = result["decision_matches"]
    assert {hit["id"] for hit in hits} == set(related)
    assert all(h["matched"] == "some words" for h in hits)


@pytest.mark.parametrize("query", ["parcel age and parcel pickup hours", "parcel pickup hours parcel age"])
def test_short_subject_alongside_a_long_one(brain, query):
    primary = decide(brain, "Parcel pickup hours: parcel age", "parcel age parcel pickup hours")
    target = decide(brain, "Parcel age: count days")
    decide(brain, "Parcel age: count weeks", project="other")
    args = ("--limit", "1", "--type", "decision", "--project", "demo")
    result = brain.ok("search", query, *args)
    assert result["items"][0]["id"] == primary["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched"] == "some words"
    for other in ("parcel age pickup hours", query + " mailing", "age parcel parcel pickup hours"):
        assert "decision_matches" not in brain.ok("search", other, *args)
    assert "decision_matches" not in brain.ok("search", query, *args, "--tag", "parcel-pickup-hours")
    decide(brain, "Parcel age: allow exceptions")
    assert "decision_matches" not in brain.ok("search", query, *args)


def test_two_short_subjects_can_repeat_a_word(brain):
    first = decide(brain, "Parcel pickup: parcel age")
    second = decide(brain, "Parcel age: count days")
    result = brain.ok("search", "parcel pickup and parcel age", "--limit", "1", "--project", "demo")
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == second["decision_id"] and hit["matched"] == "some words"


def test_two_named_subjects_skip_an_unsupported_neighbor(brain, monkeypatch):
    from mima import graph

    first = decide(brain, "Warehouse inventory: restock")["decision_id"]
    second = decide(brain, "Rebate policy: refunds")["decision_id"]
    weak = decide(brain, "Routing: warehouse")["decision_id"]
    scores = {weak: 1., first: .9, second: .8}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", "warehouse inventory rebate policy", "--project", "demo", "--limit", "2")
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {first, second}
    assert "decision_matches" not in result


def test_one_slot_preserves_the_unseen_long_subject(brain):
    first = decide(brain, "Summary: parcel courier", "parcel age courier pickup hours")
    choices = [decide(brain, "Courier pickup hours: weekdays")]
    decide(brain, "Parcel age: count days")
    for n in range(3):
        choices.append(decide(brain, f"Topic{n}: courier pickup hours"))
    result = brain.ok("search", "parcel age courier pickup hours", "--limit", "1", "--project", "demo")
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] in {choice["decision_id"] for choice in choices}


def test_same_field_prefers_exact_exclusion_to_scattered_terms(brain):
    first = decide(brain, "Snow fields: snow fields", "snow fields")
    decide(brain, "Other: no", "no", "snow on fields")
    target = decide(brain, "Policy: no", "no", "Avoid snow fields " + "elsewhere " * 20)
    result = brain.ok("search", "snow fields", "--limit", "1", "--project", "demo")
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched_field"] == "rules_out"


@pytest.mark.parametrize("other", [
    "snow in distant fields after survey",
    "snow in fields fields survey",
    "survey elsewhere, snow in fields for the surveyor",
])
def test_same_field_prefers_content_phrase_to_scattered_terms(brain, other):
    first = decide(brain, "Snow fields survey: snow fields survey")
    decide(brain, "Other: no", "no", other)
    target = decide(brain, "Policy: no", "no", "Avoid snow in fields for the survey " + "elsewhere " * 20)
    result = brain.ok("search", "snow fields survey", "--limit", "1", "--project", "demo")
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched_field"] == "rules_out"


@pytest.mark.parametrize("wording", ["open close open lock", "open and close or open the lock"])
def test_same_field_preserves_repeated_content_words(brain, wording):
    first = decide(brain, "Open close lock: open close lock")
    decide(brain, "Other: no", "no", "open close lock")
    target = decide(brain, "Policy: no", "no", "Avoid " + wording + " elsewhere" * 20)
    result = brain.ok("search", "open close open lock", "--limit", "1", "--project", "demo")
    assert result["items"][0]["id"] == first["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched_field"] == "rules_out"


def test_project_warnings_are_scoped_and_clear_after_review_and_repair(brain, monkeypatch):
    from mima import graph

    monkeypatch.setattr(graph, "embed_texts", lambda texts, **kwargs: None)
    rep = report(brain, "How should we store files?")
    # Legacy libraries only report coverage gaps after the first stored vector.
    import sqlite3
    with sqlite3.connect(brain.db) as conn:
        conn.execute("DELETE FROM meta WHERE key='embedding_provider'")
    first = decide(brain, "Backup: daily", "cheap", "none", rep)
    decide(brain, "Other: elsewhere", project="other")
    assert "warnings" not in brain.ok("next", "--project", "other")
    assert "warnings" not in brain.ok("next", "--scope", "general")
    monkeypatch.setattr(graph, "embed_texts", lambda ts, **kwargs: ("fixture", [graph.pack_vec([1.])] * len(ts)))
    decide(brain, "Expiry: monthly")
    for args in ((), ("--compact",)):
        warnings = brain.ok("next", "--project", "demo", *args)["warnings"]
        assert warnings["unreviewed_citations"] == {
            "count": 1, "decision_id": first["decision_id"], "report_id": rep,
        }
        assert warnings["partial_decision_vectors"] == {"stored": 1, "total": 2, "models": 1}
    brain.ok("decision", "review", rep, "--finding", "Checked")
    assert "warnings" not in brain.ok("next", "--project", "demo", "--compact")


def test_semantic_alternatives_are_bounded_scoped_and_reuse_query(brain, monkeypatch):
    from mima import graph

    calls = []

    def embed(texts, **kwargs):
        calls.extend(texts)
        return "demo", [graph.pack_vec([1., 0.] if "unlock" in t or t == "restore account access" else [0.2, 1.]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    decoy = decide(brain, "Account: layout")
    target = decide(brain, "Recovery: reset credentials", "unlock")
    decide(brain, "Recovery: different site", "unlock", project="other")
    calls.clear()
    query = "restore account access"
    result = brain.ok("search", query, "--project", "demo", "--limit", "1")
    assert result["items"][0]["id"] == decoy["decision_id"]
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"] and hit["matched"] == "semantic"
    assert calls == [query]
    assert "decision_matches" not in brain.ok("search", query, "--project", "demo", "--limit", "1", "--tag", "account")


def test_two_short_distinct_phrases_can_surface_multiple_rules(brain):
    for n in range(3):
        decide(brain, f"Remote access: exception {n}", "remote access retention lock")
    required = {decide(brain, f"Retention lock: {name}")["decision_id"] for name in ("release", "expiry")}
    args = ("search", "remote access retention lock", "--limit", "3", "--project", "demo")
    result = brain.ok(*args)
    assert required == {r["id"] for r in result["decision_matches"]}
    assert "decision_matches" not in brain.ok(*args, "--tag", "remote-access")


def test_one_reviewed_finding_can_surface_a_decision_without_direct_hits(brain):
    rep = report(brain, "How are ledgers isolated?")
    phrase = "partner delivery replay"
    target = decide(brain, "Ledger keys: isolate by tenant", "opaque tokens", "none", rep)
    args = ("search", phrase, "--project", "demo", "--type", "decision")
    brain.ok("decision", "review", rep, "--draft", "--finding", phrase)
    assert "decision_matches" not in brain.ok(*args)
    brain.ok("decision", "review", rep, "--finding", "partner delivery", "--finding", "replay")
    assert "decision_matches" not in brain.ok(*args)
    brain.ok("decision", "review", rep, "--finding", phrase)
    result = brain.ok(*args)
    assert not result["items"] and result["count"] == 0
    hit, = result["decision_matches"]
    assert hit == {"id": target["decision_id"], "scope": "project:demo", "trust": "owner_record",
                   "choice": target["choice"], "matched_field": "finding", "matched_id": rep}
    assert rep in brain.run(*args).stdout
    assert "decision_matches" not in brain.ok(*args, "--tag", "elsewhere")
    assert "decision_matches" not in brain.ok("search", phrase, "--project", "demo", "--type", "finding")
    assert "decision_matches" not in brain.ok("search", "partner replay", "--project", "demo")
    reply = mcp._call_tool("mima_search", dict(query=phrase, types=["decision"], project="demo", compact=True),
                           db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result
    decide(brain, "Ledger update: moved", supersedes=target["decision_id"])
    assert "decision_matches" not in brain.ok(*args)


def test_matching_implementation_is_scoped_deduplicated_and_never_quoted(brain):
    phrase = "RÉCEPTION différée événement"

    def attach(key, note):
        return brain.ok("decision", "implement", "--decision", key, "--repo", "inbox", "--ref", "abfed20",
                        "--notes", note)["implementation_id"]

    target = decide(brain, "Receipts: defer publication")["decision_id"]
    attach(decide(brain, "Other: defer publication", project="other")["decision_id"], phrase)
    split = decide(brain, "Split: ignore")["decision_id"]
    attach(split, "réception différée")
    attach(split, "événement")
    attach(split, "réception différée événements")
    refs = {attach(target, phrase + " private-suffix") for _ in range(2)}
    args = ("search", phrase.lower(), "--project", "demo", "--compact")
    result = brain.ok(*args)
    h, = result["decision_matches"]
    assert h["id"] == target and h["matched_id"] in refs and h["matched_field"] == "implementation"
    assert "private-suffix" not in json.dumps(result)
    assert "decision_matches" not in brain.ok(*args, "--tag", "split")
    assert "decision_matches" not in brain.ok(*args, "--type", "report")
    assert target in brain.run(*args).stdout


def test_linked_matches_share_budget_with_direct_fields(brain):
    phrase = "incoming queue timeout"
    target = decide(brain, "Network: track stalls")["decision_id"]
    brain.ok("decision", "implement", "--decision", target, "--repo", "demo", "--ref", "ffe2345", "--notes", phrase)
    for n in range(5):
        decide(brain, f"Topic{n}: {phrase}")
    for limit in (1, 2, 3):
        data = brain.ok("search", phrase, "--limit", str(limit), "--project", "demo")
        hits = data["decision_matches"]
        assert len(hits) == min(limit, 6 - limit)
        assert all(i["matched_field"] == "choice" for i in hits[:min(limit, 5 - limit)])
        assert not {i["id"] for i in hits}.intersection(i["id"] for i in data["items"])


def test_weak_title_does_not_hide_supported_semantic_alternative(brain):
    import sqlite3
    from contextlib import closing

    from mima import index

    primary = decide(brain, "Account: primary account")
    other = decide(brain, "Restore: restore records")
    weak = decide(brain, "Access: manually", "documentation")
    good = decide(brain, "Credentials: unlock", "account")
    unrelated = decide(brain, "Settings: unrelated")
    items = [{"id": d["decision_id"]} for d in (primary, other)]
    scores = [(d["decision_id"], score) for d, score in ((primary, 1.), (unrelated, .99), (good, .98))]
    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row
        hits = index.decision_matches(db, "restore account access manually", items, project="demo",
                                      types=("decision",), limit=2, tags=(), scope=None, semantic=scores)
    assert [(i["id"], i["matched"]) for i in hits] == [
        (weak["decision_id"], "some words"), (good["decision_id"], "semantic"),
    ]


def test_long_queries_can_match_separate_phrases_but_prefer_complete_links(brain):
    rep = report(brain, "How are deliveries handled?")
    brain.ok("decision", "review", rep, "--finding", "Tenant, and receipt: keys.")
    first = decide(brain, "Isolation: opaque tokens", "boundary", "none", rep)["decision_id"]
    second = decide(brain, "Completion: after success")["decision_id"]
    brain.ok("decision", "implement", "--decision", second, "--repo", "demo", "--ref", "affe123",
             "--notes", "batch processing retries")
    query = "tenant receipt keys batch processing retries"
    args = ("search", query, "--project", "demo", "--type", "decision")
    hits = brain.ok(*args)["decision_matches"]
    assert {h["id"] for h in hits} == {first, second}
    assert all(h["matched"] == "some words" for h in hits)
    assert f"(some words) {rep}" in brain.run(*args).stdout
    assert "decision_matches" not in brain.ok("search", "tenant receipt tenant keys retry manual job",
                                               "--project", "demo", "--type", "decision")
    brain.ok("decision", "review", rep, "--finding", query)
    hit, = brain.ok(*args)["decision_matches"]
    assert hit["id"] == first and "matched" not in hit


def test_two_unsupported_neighbors_do_not_hide_a_supported_paraphrase(brain, monkeypatch):
    from mima import graph

    query = "restore account access"
    first = decide(brain, "Accounts: contact details")["decision_id"]
    second = decide(brain, "Restore: archives")["decision_id"]
    leader = decide(brain, "Identity: reset credentials")["decision_id"]
    guess = decide(brain, "History: recent signins")["decision_id"]
    target = decide(brain, "Recovery: unlock", "unlock blocked accounts")["decision_id"]
    scores = {leader: 1., guess: .99, target: .98, first: .8, second: .7}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", query, "--project", "demo", "--limit", "2")
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {first, second}
    assert [h["id"] for h in result["decision_matches"]] == [leader, target]
    # When the leading decision ranks on words, still skip unsupported guesses.
    scores[first] = 1.01
    scores[leader] = .97
    assert [h["id"] for h in brain.ok(*args)["decision_matches"]] == [target]


def test_shared_note_and_evidence_limits_keep_active_scoped_decisions(brain):
    phrase = "settlement ledger cutoff"
    rep = report(brain, "How are accounts closed?")
    brain.ok("decision", "review", rep, "--finding", "Close on business days.")
    old = decide(brain, "Closing: legacy", "old", "none", rep)["decision_id"]
    active = []
    for n in range(5):
        row = decide(brain, f"Closing: rule {n}", "current", "none", rep,
                     supersedes=old if not n else "none")
        active.append(row["decision_id"])
    foreign = decide(brain, "Closing: foreign", project="other")["decision_id"]
    for key in [old, foreign, *active]:
        brain.ok("decision", "implement", "--decision", key, "--repo", "demo",
                 "--ref", "abe1234", "--notes", phrase)
    args = ("search", phrase, "--project", "demo", "--type", "decision")
    result = brain.ok(*args)
    assert not result["items"]
    pointers = result["decision_matches"]
    assert len(pointers) == 3
    assert len({h["id"] for h in pointers}) == 3
    assert {h["id"] for h in pointers} < set(active)
    assert pointers == brain.ok(*args, "--compact")["decision_matches"]
    read = brain.ok("read", active[0])
    assert read["more_shared_evidence_decisions"] is True
    assert len(read["shared_evidence_decisions"]) == 3
    assert {h["id"] for h in read["shared_evidence_decisions"]} < set(active[1:])


def test_strong_title_allows_only_a_close_alternative_covering_both_topics(brain):
    import sqlite3
    from contextlib import closing

    from mima import index

    strong = decide(brain, "Remote billing cutoff: midnight")
    leader = decide(brain, "Billing adjustments: current month")
    target = decide(brain, "Billing credits: next invoice", "late adjustments")
    same_topic = decide(brain, "Remote access", "cutoff")
    other_topic = decide(brain, "Refunds: next invoice", "late adjustments")
    items = [{"id": d["decision_id"]} for d in (leader, strong)]

    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row

        def alternatives(second, score=.98):
            scores = [(leader["decision_id"], 1.), (second["decision_id"], score)]
            return index.decision_matches(db, "remote billing cutoff adjustments", items,
                                          project="demo", types=("decision",), limit=2,
                                          tags=(), scope=None, semantic=scores)

        hit, = alternatives(target)
        assert hit["id"] == target["decision_id"] and hit["matched"] == "semantic"
        assert not alternatives(same_topic)
        assert not alternatives(other_topic)
        assert not alternatives(target, .85)


@pytest.mark.parametrize("title, why, visible, recover", [
    ("Warnings: notify", "report", "Memos: other", True),
    ("Warnings: notify", "other", "Memos: other", False),
    ("Alerts: warnings", "report", "Memos: other", False),
    ("Warnings: notify", "report", "Warning: other", False),
])
def test_keyword_result_displaced_by_vectors(brain, monkeypatch, title, why, visible, recover):
    from mima import graph

    primary = decide(brain, "Archive export: archive export", "archive export")["decision_id"]
    target = decide(brain, title, why)["decision_id"]
    extra = decide(brain, visible)["decision_id"]
    scores = {}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", "archive export warning report", "--project", "demo", "--limit", "2")
    assert [h["id"] for h in brain.ok(*args)["items"]] == [primary, target]
    scores.update({extra: 1., primary: .98})
    result = brain.ok(*args)
    assert [h["id"] for h in result["items"]] == [primary, extra]
    expected = [target] if recover else []
    assert [h["id"] for h in result.get("decision_matches", [])] == expected


def test_ranked_link_suppresses_weak_neighbors_but_preserves_a_second_topic(brain, monkeypatch):
    from mima import graph

    query = "warehouse inventory rebate policy"
    first = decide(brain, "Warehouse inventory: restock")["decision_id"]
    second = decide(brain, "Rebate policy: refunds")["decision_id"]
    weak = decide(brain, "Routing: warehouse")["decision_id"]
    related = decide(brain, "Credits: warehouse rebate")["decision_id"]
    scores = {weak: 1., related: .99, first: .9, second: .8}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", query, "--project", "demo", "--limit", "2")
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {first, second}
    assert [h["id"] for h in result["decision_matches"]] == [weak, related]
    brain.ok("decision", "implement", "--decision", first, "--repo", "demo",
             "--ref", "abe1234", "--notes", query)
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {first, second}
    hit, = result["decision_matches"]
    assert hit["id"] == related and hit["matched"] == "semantic"


def test_visible_title_pair_requires_support_for_semantic_runner_up(brain):
    import sqlite3
    from contextlib import closing

    from mima import index

    first = decide(brain, "Ticket exchange: terms")["decision_id"]
    second = decide(brain, "Exchange deadline: cutoff")["decision_id"]
    leader = decide(brain, "Returns: ticket refunds")["decision_id"]
    unrelated = decide(brain, "Seats: allocate by row")["decision_id"]
    body = decide(brain, "Swaps: apply online", "tickets")["decision_id"]
    title = decide(brain, "Ticket exchange: exceptions")["decision_id"]
    items = [{"id": first}, {"id": second}]
    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row

        def suggestions(*scores):
            hits = index.decision_matches(db, "ticket exchange deadline", items, project="demo",
                                          scope=None, types=("decision",), limit=2, tags=(),
                                          semantic=[(leader, 1.), *scores])
            return [hit["id"] for hit in hits]

        # Don't replace an unsupported second guess with a third one.
        assert suggestions((unrelated, .99), (body, .98)) == [leader]
        assert suggestions((body, .94)) == [leader, body]
        assert suggestions((title, .94)) == [leader, title]


def test_one_shared_title_word_can_hide_a_close_paraphrase(brain, monkeypatch):
    from mima import graph

    first = decide(brain, "Ticket exchange: terms")["decision_id"]
    second = decide(brain, "Ticket transfer: restrictions")["decision_id"]
    leader = decide(brain, "Rehearsal capacity: exclude technicians")["decision_id"]
    comp = decide(brain, "Comp allocation: two per performer")["decision_id"]
    scores = {leader: 1., comp: .98, first: .8, second: .7}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", "free tickets for musicians", "--project", "demo", "--limit", "2")
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {first, second}
    assert [h["id"] for h in result["decision_matches"]] == [leader, comp]
    scores[comp] = .85
    assert [h["id"] for h in brain.ok(*args)["decision_matches"]] == [leader]


def test_displaced_keyword_shortlist_uses_original_rank(brain, monkeypatch):
    from mima import graph

    # A weak sixth keyword hit does not become a strong suggestion just
    # because the five better hits all have vectors.
    for n in range(6):
        decide(brain, f"Warnings: report {n}", project="other")
    ranked = [decide(brain, f"Archive export: archive export {n}")["decision_id"]
              for n in range(5)]
    weak = decide(brain, "Warnings: notify", "report")["decision_id"]
    extra = decide(brain, "Memos: other")["decision_id"]
    scores = {}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", "archive export warning report", "--project", "demo", "--limit", "6")
    assert brain.ok(*args)["items"][-1]["id"] == weak
    scores.update({key: .9 for key in ranked})
    scores[extra] = 1.
    result = brain.ok(*args)
    assert {h["id"] for h in result["items"]} == {*ranked, extra}
    assert weak not in {h["id"] for h in result.get("decision_matches", [])}


def test_two_evidence_phrases_can_share_query_words(brain):
    rep = report(brain, "How are invoices handled?")
    brain.ok("decision", "review", rep, "--finding", "tenant receipt keys")
    first = decide(brain, "Isolation: opaque tokens", "boundary", "none", rep)["decision_id"]
    second = decide(brain, "Completion: after success")["decision_id"]
    brain.ok("decision", "implement", "--decision", second, "--repo", "demo", "--ref", "affe123",
             "--notes", "tenant receipt retries")
    args = ("--project", "demo", "--type", "decision")
    result = brain.ok("search", "tenant receipt keys tenant receipt retries", *args)
    assert result["count"] == 0
    assert {h["id"] for h in result["decision_matches"]} == {first, second}
    assert all(h["matched"] == "some words" for h in result["decision_matches"])
    assert "decision_matches" not in brain.ok("search", "tenant receipt keys tenant retries", *args)
    # A complete link still takes precedence.
    brain.ok("decision", "review", rep, "--finding", "tenant receipt keys and retries")
    hit, = brain.ok("search", "tenant receipt keys tenant receipt retries", *args)["decision_matches"]
    assert hit["id"] == first and "matched" not in hit


def test_complementary_links_can_displace_scattered_words(brain):
    from contextlib import closing
    import sqlite3

    from mima import index

    query = "tenant receipt keys tenant receipt retries"
    scattered = "tenant limits receipt code keys plus retries"
    visible = [decide(brain, f"Topic{n}: tenant delivery")["decision_id"] for n in range(3)]
    for n in range(3):
        decide(brain, f"Queue{n}: backlog", scattered + " extra" * (10 * n))
    rep = report(brain, "How are invoices handled?")
    brain.ok("decision", "review", rep, "--finding", "tenant receipt keys")
    first = decide(brain, "Isolation: opaque tokens", "boundary", "none", rep)["decision_id"]
    second = decide(brain, "Completion: after success", scattered + " with a longer explanation")["decision_id"]
    brain.ok("decision", "implement", "--decision", second, "--repo", "demo", "--ref", "affe123",
             "--notes", "tenant receipt retries")
    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row

        def lookup(limit):
            return index.decision_matches(
                db, query, [{"id": k} for k in visible[:limit]],
                project="demo", scope=None, types=("decision",), limit=limit, tags=(),
            )

        assert lookup(1)[0]["matched_field"] == "rationale"
        assert {h["id"]: h["matched_field"] for h in lookup(2)} == {first: "finding", second: "rationale"}
        exact = decide(brain, "Combined: two subjects", query)["decision_id"]
        hits = lookup(3)
        assert hits[0]["id"] == exact
        assert {h["id"] for h in hits} == {first, second, exact}
        assert lookup(2)[0]["id"] == exact


def test_one_complete_passage_suppresses_an_apparent_pair(brain):
    query = "tenant receipt keys tenant receipt retries"
    args = ("search", query, "--project", "demo", "--type", "decision")
    keys = []
    for n, note in enumerate(("tenant receipt keys", "tenant receipt retries")):
        key = decide(brain, f"Note{n}: policy")["decision_id"]
        brain.ok("decision", "implement", "--decision", key, "--repo", "demo", "--ref", "affe123",
                 "--notes", note)
        keys.append(key)
    rep = report(brain, "How are invoices handled?")
    brain.ok("decision", "review", rep, "--finding", "tenant limits receipt code keys plus retries")
    third = decide(brain, "Pricing: boundary", "pricing", "none", rep)["decision_id"]
    hits = brain.ok(*args)["decision_matches"]
    assert hits[0]["id"] == third
    assert {h["id"] for h in hits[1:] if h["matched"] == "some words"} == set(keys)
    brain.ok("decision", "review", rep, "--finding", "tenant receipt keys and tenant receipt retries")
    hit, = brain.ok(*args)["decision_matches"]
    assert hit["id"] == third and "matched" not in hit


def test_overlapping_partial_link_uses_spare_space_after_a_title(brain):
    from contextlib import closing
    import sqlite3

    from mima import index

    visible = [decide(brain, f"Tenant receipts: detail {n}")["decision_id"] for n in range(2)]
    other = decide(brain, "Tenant refund window: 14 days")["decision_id"]
    linked = decide(brain, "Isolation: opaque tokens")["decision_id"]
    brain.ok("decision", "implement", "--decision", linked, "--repo", "demo", "--ref", "affe123",
             "--notes", "tenant receipt keys")
    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row

        def lookup(limit):
            return index.decision_matches(
                db, "tenant receipt keys tenant refund window", [{"id": k} for k in visible[:limit]],
                project="demo", scope=None, types=("decision",), limit=limit, tags=(),
            )

        assert [h["id"] for h in lookup(1)] == [other]
        assert [h["id"] for h in lookup(2)] == [other, linked]


def test_long_search_recovers_only_a_named_displaced_subject(brain, monkeypatch):
    from mima import graph

    first = decide(brain, "Archive export: daily billing statements")["decision_id"]
    target = decide(brain, "Vessel identity: preserve codes")["decision_id"]
    extra = decide(brain, "Displays: estimates")["decision_id"]
    scores = {}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    query = "archive export daily billing statements collect separate charges before vessel identity"
    args = ("--project", "demo", "--limit", "2")
    assert [h["id"] for h in brain.ok("search", query, *args)["items"]] == [first, target]
    scores.update({extra: 1., first: .98})
    result = brain.ok("search", query, *args)
    assert [h["id"] for h in result["items"]] == [first, extra]
    hit, = result["decision_matches"]
    assert hit["id"] == target and hit["matched"] == "some words"
    for other in (query.replace("vessel identity", "identity vessel"),
                  query.replace("archive export", "export archive"),
                  query.replace("vessel identity", "vessel before identity"),
                  query + " one two three four five six seven eight nine ten"):
        assert "decision_matches" not in brain.ok("search", other, *args)


def test_long_question_recovers_close_second_only_with_a_title_phrase(brain, monkeypatch):
    from mima import graph

    first = decide(brain, "Archive export: daily billing statements")["decision_id"]
    other = decide(brain, "Invoice delivery: collect separate charges before export")["decision_id"]
    target = decide(brain, "Short vessel identifiers: preserve codes")["decision_id"]
    outside = decide(brain, "Vessel identifier: separate fleet", project="other")["decision_id"]
    scores = {first: 1., target: .98, other: .6}
    calls = []

    def vectors(conn, query, **kwargs):
        calls.append(query)
        return scores

    monkeypatch.setattr(graph, "vector_scores", vectors)
    query = "archive export daily billing statements collect separate charges before vessel identifier"
    args = ("--project", "demo", "--limit", "2", "--type", "decision")
    result = brain.ok("search", query, *args)
    assert calls == [query]
    assert [r["id"] for r in result["items"]] == [first, other]
    hit, = result["decision_matches"]
    assert (hit["id"], hit["matched_field"], hit["matched"]) == (target, "choice", "some words")
    assert brain.ok("search", query, *args, "--compact")["decision_matches"] == [hit]
    for suffix in ("identifier vessel", "vessel before identifier", "vessel codes"):
        changed = query.replace("vessel identifier", suffix)
        assert "decision_matches" not in brain.ok("search", changed, *args)
    scores[target] = .90
    assert "decision_matches" not in brain.ok("search", query, *args)
    scores[outside] = .99
    assert "decision_matches" not in brain.ok("search", query, *args)


def cited_request(brain, prompt, *, project="demo"):
    req = brain.ask(project, prompt)
    text = brain.report_text(req["marker_line"], "## Analysis\nReview me")
    rep = brain.import_file("answer.md", text)["report_id"]
    return req["request_id"], rep


def test_request_excerpt_follows_only_reviewed_same_project_evidence(brain):
    phrase = "réception différée événement réseau fermé"
    request, rep = cited_request(brain, "How are ledgers isolated?\n" + phrase.upper() + " private-suffix")
    target = decide(brain, "Tenant keys: isolate", "audit", "none", rep)
    decide(brain, "Other: outside", project="other")
    args = ("search", phrase, "--project", "demo", "--type", "decision")
    brain.ok("decision", "review", rep, "--draft", "--finding", "Provisional")
    assert "decision_matches" not in brain.ok(*args)
    brain.ok("decision", "review", rep, "--finding", "Checked")
    result = brain.ok(*args)
    assert not result["items"] and result["count"] == 0
    hit, = result["decision_matches"]
    assert hit == {"id": target["decision_id"], "scope": "project:demo", "trust": "owner_record",
                   "choice": target["choice"], "matched_field": "request", "matched_id": request}
    assert request in brain.run(*args).stdout
    assert "private-suffix" not in json.dumps(result)
    assert "private-suffix" in brain.ok("read", request)["prompt_text"]
    assert "decision_matches" not in brain.ok(*args, "--tag", "elsewhere")
    assert "decision_matches" not in brain.ok("search", phrase, "--project", "other")
    assert "decision_matches" not in brain.ok("search", phrase, "--project", "demo", "--type", "finding")
    reply = mcp._call_tool("mima_search", dict(query=phrase, types=["decision"], project="demo", compact=True),
                           db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result
    decide(brain, "Tenant keys: moved", supersedes=target["decision_id"])
    assert "decision_matches" not in brain.ok(*args)


def test_request_excerpt_requires_one_unambiguous_phrase_and_enough_space(brain):
    phrase = "partner delivery replay audit window"
    request, rep = cited_request(brain, "How are ledgers isolated?\nPartner delivery and replay audit window\nlock")
    brain.ok("decision", "review", rep, "--finding", "Checked")
    ids = {decide(brain, name, "why", "none", rep)["decision_id"] for name in ("Keys: isolate", "Fees: split")}
    args = ("--project", "demo", "--type", "decision")
    for query in ("partner delivery replay audit", "partner delivery replay replay audit",
                  "delivery replay audit window lock", "partner delivery audit replay window",
                  "partner delivery replay audit win"):
        assert "decision_matches" not in brain.ok("search", query, *args)
    assert "decision_matches" not in brain.ok("search", phrase, *args, "--limit", "1")
    brain.ask("other", "Other title\n" + phrase)
    hits = brain.ok("search", phrase, *args, "--limit", "2")["decision_matches"]
    assert {h["id"] for h in hits} == ids and all(h["matched_id"] == request for h in hits)
    brain.ask("demo", "Another title\n" + phrase)
    assert "decision_matches" not in brain.ok("search", phrase, *args)


def test_commit_lookup_uses_scoped_active_implementations_even_without_ranked_hits(brain):
    ref = "acb123d" + "0" * 33
    target = decide(brain, "Receipts: defer publication")
    refs = {brain.ok("decision", "implement", "--decision", target["decision_id"], "--repo", "demo",
                     "--ref", ref, "--notes", "private-suffix")["implementation_id"] for _ in range(2)}
    foreign = decide(brain, "Other: defer delivery", project="other")["decision_id"]
    brain.ok("decision", "implement", "--decision", foreign, "--repo", "other", "--ref", ref[:7] + "a")
    args = ("--type", "decision", "--project", "demo")
    result = brain.ok("search", ref, *args)
    assert result["count"] == 0
    hit, = result["decision_matches"]
    assert hit["matched_id"] in refs
    assert hit == {"id": target["decision_id"], "choice": target["choice"], "matched_field": "implementation",
                   "matched_id": hit["matched_id"], "scope": "project:demo", "trust": "owner_record"}
    assert "private-suffix" not in json.dumps(result)
    reply = mcp._call_tool("mima_search", dict(query=ref[:7].upper(), types=["decision"],
                                                project="demo", compact=True), db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == dict(result, query=ref[:7].upper())
    assert hit["matched_id"] in brain.run("search", ref, *args).stdout
    assert "decision_matches" not in brain.ok("search", ref, *args, "--tag", "missing")
    assert "decision_matches" not in brain.ok("search", ref, "--type", "finding", "--project", "demo")
    assert "decision_matches" not in brain.ok("search", ref[:7], "--scope", "all")
    for invalid in (ref[:6], ref + "b", "use " + ref, ref + "-", ref[:-1] + "*"):
        assert "decision_matches" not in brain.ok("search", invalid, *args)
    decide(brain, "Receipts: replaced", supersedes=target["decision_id"])
    assert "decision_matches" not in brain.ok("search", ref, *args)


def test_commit_prefix_collision_in_history_and_non_hash_ref(brain):
    ref = "0ffa943"
    for label, suffix in (("Main", "b"), ("Branch", "-test"), ("Old", "c")):
        key = decide(brain, label + ": queue workers")["decision_id"]
        brain.ok("decision", "implement", "--decision", key, "--repo", "queue", "--ref", ref + suffix)
        if label == "Main":
            target = key
        if label == "Branch":
            hit, = brain.ok("search", ref, "--project", "demo")["decision_matches"]
            assert hit["id"] == target
    decide(brain, "Replacement: use workers", supersedes=key)
    for extra in ((), ("--tag", "main"), ("--active-only",)):
        assert "decision_matches" not in brain.ok("search", ref, "--project", "demo", *extra)
    hit, = brain.ok("search", ref + "b", "--project", "demo")["decision_matches"]
    assert hit["id"] == target


def test_commit_pointers_fill_only_unused_slots(brain):
    ref = "1cfeda0"
    for n in range(5):
        key = decide(brain, f"Topic{n}: " + (ref if n < 3 else "cache"))["decision_id"]
        brain.ok("decision", "implement", "--decision", key, "--repo", "queue", "--ref", ref)
    for limit in (1, 2, 3, 10):
        data = brain.ok("search", ref, "--project", "demo", "--limit", str(limit))
        hits = data["decision_matches"]
        assert len(hits) == min(limit, 5 - len(data["items"]))
        fields = min(limit, max(0, 3 - limit))
        assert all(x["matched_field"] == "choice" for x in hits[:fields])
        assert all(x["matched_field"] == "implementation" for x in hits[fields:])
        assert len({x["id"] for x in data["items"] + hits}) == len(data["items"]) + len(hits)


def test_pasted_test_name_matches_one_active_field_without_literal_hits(brain):
    query = "test_retries_after_failed_uploads"
    target = decide(brain, "Backoff: pause", "Retry after a failed upload")
    decide(brain, "Split: retry after", "failed uploads")
    decide(brain, "Other: retry after a failed upload", project="other")
    args = ("--type", "decision", "--project", "demo")
    result = brain.ok("search", query, *args)
    assert result["count"] == 0 and not result["items"]
    hit, = result["decision_matches"]
    assert hit == {"id": target["decision_id"], "choice": target["choice"], "matched_field": "rationale",
                   "scope": "project:demo", "trust": "owner_record"}
    reply = mcp._call_tool("mima_search", dict(query=query, types=["decision"], project="demo",
                                                compact=True), db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result
    assert "decision_matches" not in brain.ok("search", query, *args, "--tag", "missing")
    assert "decision_matches" not in brain.ok("search", query, "--type", "finding", "--project", "demo")
    for other in ("test_failed_upload", query[5:], query + "()", "run " + query):
        assert "decision_matches" not in brain.ok("search", other, *args)
    decide(brain, "Backoff: removed", supersedes=target["decision_id"])
    assert "decision_matches" not in brain.ok("search", query, *args)


def test_pasted_test_names_keep_literal_hits_and_limits(brain):
    query = "test_pending_batch_cleanup"
    for n in range(5):
        decide(brain, f"Topic{n}: pending batch cleanup")
    for limit in (1, 2, 5):
        result = brain.ok("search", query, "--project", "demo", "--limit", str(limit))
        assert len(result["decision_matches"]) == min(limit, 3)
    literal = decide(brain, "Regression: " + query)
    result = brain.ok("search", query, "--project", "demo")
    assert [r["id"] for r in result["items"]] == [literal["decision_id"]]
    assert "decision_matches" not in result


def test_pasted_test_name_complements_semantic_results(brain, monkeypatch):
    from mima import graph

    target = decide(brain, "Cleanup: pending batch cleanup")["decision_id"]
    other = decide(brain, "Timeout: what if you wait")["decision_id"]
    assert "decision_matches" not in brain.ok("search", "test_what_if_you", "--project", "demo")
    scores = {other: .9}
    monkeypatch.setattr(graph, "vector_scores", lambda *a, **kw: scores)
    args = ("search", "test_pending_batch_cleanup", "--project", "demo")
    result = brain.ok(*args)
    assert [x["id"] for x in result["items"]] == [other]
    assert [x["id"] for x in result["decision_matches"]] == [target]
    scores[target] = .95
    result = brain.ok(*args)
    assert [x["id"] for x in result["items"]] == [target, other]
    assert "decision_matches" not in result


def record_check(brain, decision, notes, status="pass"):
    imp = brain.ok("decision", "implement", "--decision", decision["decision_id"],
                   "--repo", "demo", "--ref", "affe555")["implementation_id"]
    return brain.ok("decision", "verify", "--implementation", imp,
                    "--status", status, "--notes", notes)["verification_id"]


@pytest.mark.parametrize("prefix", ["", "tests/test_queue.py::"])
def test_pasted_test_name_follows_a_whole_identifier_in_a_check(brain, prefix):
    name = "test_retries_after_failed_uploads"
    target = decide(brain, "Backoff: pause")
    check = record_check(brain, target, f"pytest tests/test_queue.py::{name} private-suffix", "fail")
    record_check(brain, target, name + "_twice")
    record_check(brain, decide(brain, "Prefix: skip"), "old_" + name)
    record_check(brain, decide(brain, "Case: skip"), name.replace("failed", "Failed"))
    record_check(brain, decide(brain, "Elsewhere: delay", project="other"), name)
    args = ("search", prefix + name, "--type", "decision", "--project", "demo")
    result = brain.ok(*args)
    hit, = result["decision_matches"]
    assert hit["id"] == target["decision_id"]
    assert hit["matched_field"] == "verification" and hit["matched_id"] == check
    assert "private-suffix" not in json.dumps(result)
    assert "decision_matches" not in brain.ok(*args, "--tag", "missing")


def test_pasted_name_preserves_field_pointer_and_skips_overflowing_checks(brain):
    name = "test_retries_after_failed_uploads"
    field = decide(brain, "Backoff: retry after a failed upload")
    record_check(brain, field, name)
    others = [decide(brain, choice) for choice in ("Queue: pause", "Delivery: wait")]
    for other in others:
        record_check(brain, other, name)
    args = ("search", name, "--project", "demo", "--limit")
    first, = brain.ok(*args, "2")["decision_matches"]
    assert first["id"] == field["decision_id"] and first["matched_field"] == "choice"
    hits = brain.ok(*args, "3")["decision_matches"]
    assert hits[0] == first
    assert {h["id"] for h in hits[1:]} == {o["decision_id"] for o in others}


def test_pytest_path_keeps_filename_hits_and_uses_spare_slots(brain):
    query = "tests/test_queue.py::test_retries_after_failed_uploads"
    target = decide(brain, "Backoff: pause", "Retry after a failed upload")["decision_id"]
    path = decide(brain, "Layout: tests/test_queue.py")["decision_id"]
    decide(brain, "Other: retry after a failed upload", project="other")
    decide(brain, "Split: retry after", "failed uploads")
    args = ("--type", "decision", "--project", "demo")
    result = brain.ok("search", query, *args, "--limit", "1")
    assert [r["id"] for r in result["items"]] == [path]
    hit, = result["decision_matches"]
    assert hit["id"] == target and hit["matched_field"] == "rationale"
    reply = mcp._call_tool("mima_search", dict(query=query, types=["decision"], project="demo",
                                                limit=1, compact=True), db=str(brain.db))
    assert json.loads(reply["content"][0]["text"])["decision_matches"] == [hit]
    assert "decision_matches" not in brain.ok("search", query, *args, "--tag", "missing")
    for other in ("run " + query, query + "()", query + "[one]", query.replace(".py", ".txt")):
        assert "decision_matches" not in brain.ok("search", other, *args)
    literal = decide(brain, "Regression: " + query)["decision_id"]
    result = brain.ok("search", query, *args)
    assert result["items"][0]["id"] == literal
    assert "decision_matches" not in result


def test_pytest_path_preserves_existing_suggestions_and_excludes_ranked_ids(brain):
    query = "tests/unit/test_queue.py::test_pending_batch_cleanup"
    args = ("search", query, "--project", "demo")
    ranked = decide(brain, "Layout: test_queue.py and pending batch cleanup")["decision_id"]
    target = decide(brain, "Archive: pending batch cleanup")["decision_id"]
    assert [r["id"] for r in brain.ok(*args)["decision_matches"]] == [target]
    # Two linked notes with the full query take priority over the test name.
    for title in ("Sourcing", "Rotation"):
        d = decide(brain, title + ": policy")
        record_check(brain, d, query)
    result = brain.ok(*args, "--limit", "2")
    assert [h["matched_field"] for h in result["decision_matches"]] == ["verification"] * 2
    assert ranked in {h["id"] for h in result["items"]}
    extra = brain.ok(*args, "--limit", "3")["decision_matches"]
    assert extra[:2] == result["decision_matches"] and extra[2]["id"] == target


def test_verification_excerpt_points_to_latest_matching_check_without_quoting_notes(brain):
    query = "réception différée événement réseau distant"
    target = decide(brain, "Receipts: defer publication")
    record_check(brain, target, query)
    check = record_check(brain, target, "RÉCEPTION différée\névénement réseau distant private-suffix", "fail")
    record_check(brain, target, "different check")
    record_check(brain, decide(brain, "Other: defer delivery", project="other"), query)
    old = decide(brain, "Earlier: queue")
    record_check(brain, old, query)
    decide(brain, "Replacement: retire", supersedes=old["decision_id"])
    args = ("--type", "decision", "--project", "demo", "--limit", "1")
    result = brain.ok("search", query, *args)
    assert result["count"] == 0
    hit, = result["decision_matches"]
    assert hit == {"id": target["decision_id"], "choice": target["choice"], "matched_field": "verification",
                   "matched_id": check, "scope": "project:demo", "trust": "owner_record"}
    assert brain.ok("read", check)["status"] == "fail"
    assert check in brain.run("search", query, *args).stdout
    reply = mcp._call_tool("mima_search", dict(query=query, types=["decision"], limit=1, project="demo",
                                                compact=True), db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result
    assert "private-suffix" not in json.dumps(result)
    assert "decision_matches" not in brain.ok("search", query, *args, "--tag", "missing")
    assert "decision_matches" not in brain.ok("search", query, "--type", "finding", "--project", "demo")
    for other in (query.rsplit(" ", 1)[0], query.replace("réseau distant", "distant réseau"), query[:-1]):
        assert "decision_matches" not in brain.ok("search", other, *args)


def test_verification_excerpt_keeps_siblings_together_and_checks_separate(brain):
    query = "parallel retries avoid duplicate receipts"
    first = decide(brain, "Scheduling: queue")
    second = decide(brain, "Delivery: wait")
    record_check(brain, first, query)
    record_check(brain, second, query, "partial")
    split = decide(brain, "Logging: discard")
    record_check(brain, split, "parallel retries avoid")
    record_check(brain, split, "duplicate receipts")
    args = ("search", query, "--project", "demo")
    assert "decision_matches" not in brain.ok(*args, "--limit", "1")
    hits = brain.ok(*args, "--limit", "2")["decision_matches"]
    assert {hit["id"] for hit in hits} == {first["decision_id"], second["decision_id"]}
    hit, = brain.ok(*args, "--tag", "delivery", "--limit", "1")["decision_matches"]
    assert hit["id"] == second["decision_id"]
    # Stronger implementation evidence already covers this wording.
    imp = brain.ok("decision", "implement", "--decision", split["decision_id"], "--repo", "demo",
                   "--ref", "aabb445", "--notes", query)["implementation_id"]
    hit, = brain.ok(*args)["decision_matches"]
    assert hit["matched_id"] == imp


def test_scoped_lookup_filters_before_comparing_implementation_notes(brain):
    from contextlib import closing
    import sqlite3

    from mima import index

    notes = "scheduled bulk receipts"
    target = decide(brain, "Queue: batch requests")
    for decision, text in ((target, notes),
                           (decide(brain, "Delivery: wait"), "untagged"),
                           (decide(brain, "Queue: wait", project="other"), "foreign")):
        brain.ok("decision", "implement", "--decision", decision["decision_id"],
                 "--repo", "demo", "--ref", "affe555", "--notes", text)
    compared = set()

    def lower(value):
        if value is not None:
            compared.add(value)
            return value.lower()

    with closing(sqlite3.connect(brain.db)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("lower", 1, lower)
        hit, = index.decision_matches(db, notes, [], project="demo", tags=("queue",),
                                       scope=None, types=("decision",), limit=3)
    assert hit["id"] == target["decision_id"]
    assert notes in compared
    assert compared.isdisjoint({"untagged", "foreign"})


def test_stopwords_alone_do_not_imply_a_topic(brain, monkeypatch):
    from mima import graph

    query = "what should I do"

    def embed(texts, **kwargs):
        return "demo", [graph.pack_vec([1., 0.] if "unlock" in t or t == query else [0.2, 1.]) for t in texts]

    monkeypatch.setattr(graph, "embed_texts", embed)
    literal = decide(brain, "Accounts: what to display")
    decide(brain, "Recovery: unlock credentials")
    result = brain.ok("search", query, "--project", "demo", "--limit", "1")
    assert result["items"][0]["id"] == literal["decision_id"]
    assert "decision_matches" not in result


def test_stopwords_in_notes_do_not_count_as_content_words(brain):
    query = "what should I do with this"
    key = decide(brain, "Scheduling: queue")["decision_id"]
    brain.ok("decision", "implement", "--decision", key, "--repo", "demo", "--ref", "abfed20", "--notes", query)
    assert "decision_matches" not in brain.ok("search", query, "--project", "demo")


def test_stopword_query_keeps_literal_field_matches(brain):
    query = "what should I do"
    ids = {decide(brain, f"{name}: {query}")["decision_id"] for name in ("Billing", "Recovery")}
    result = brain.ok("search", query, "--project", "demo", "--limit", "1")
    hit, = result["decision_matches"]
    assert hit["matched_field"] == "choice"
    assert {hit["id"], result["items"][0]["id"]} == ids
