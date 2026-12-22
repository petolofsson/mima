"""Replacing decisions: asked before recording, and shown wherever old research is read or found."""

from __future__ import annotations

import json

from conftest import FIXTURES


def _decide(brain, choice: str, *, reports=(), supersedes=None, code: int = 0) -> dict:
    data = {"choice": choice, "rationale": "test", "reports": list(reports)}
    if supersedes is not None:
        data["supersedes"] = supersedes
    args = ("decision", "add", "--project", "fx", "--input", "-", "--actor", "claude")
    if code:
        return brain.fail(code, *args, input=json.dumps(data))
    return brain.ok(*args, input=json.dumps(data))


def _reviewed_report(brain, body: str) -> str:
    q = brain.ask("fx", "What strength should the Retinex pass use?")
    rep = brain.import_file(f"{q['request_id']}.md", f"Mima-Request: {q['request_id']}\n\n{body}\n")["report_id"]
    brain.ok("decision", "review", rep, "--input", str(FIXTURES / "review-digest.json"), "--actor", "claude")
    return rep


def test_similar_active_decision_must_be_settled_before_recording(brain):
    old = _decide(brain, "Retinex strength: RETINEX_STRENGTH .4 in both profiles")["decision_id"]
    _decide(brain, "Tonemap curve: fitted ACES")  # nothing in common: recorded at once

    err = _decide(brain, "Retinex strength: RETINEX_STRENGTH 0 in GZW", code=4)["error"]
    assert err["code"] == "possible_replacement"
    assert [d["id"] for d in err["details"]["similar_active_decisions"]] == [old]
    assert brain.ok("read", old)["status"] == "active"  # nothing was recorded

    new = _decide(brain, "Retinex strength: RETINEX_STRENGTH 0 in GZW", supersedes=old)
    assert new["supersedes_decision_id"] == old
    assert brain.ok("read", old)["status"] == "superseded"


def test_replaces_none_records_alongside(brain):
    first = _decide(brain, "Retinex strength: 0.4 for the Arc profile")["decision_id"]
    second = _decide(brain, "Retinex strength: 0 for the GZW profile", supersedes="none")
    assert second["supersedes_decision_id"] is None
    assert brain.ok("read", first)["status"] == "active"
    # The command-line flag says the same.
    r = brain.ok("decision", "add", "--project", "fx", "--choice", "Retinex strength: 0.2 for the demo profile",
                 "--rationale", "test", "--supersedes", "none", "--actor", "claude")
    assert r["supersedes_decision_id"] is None


def test_decision_read_keeps_next_link_and_identifies_current_choice(brain):
    first = _decide(brain, "Cache: store on disk")["decision_id"]
    middle = _decide(brain, "Cache: use RAM", supersedes=first)["decision_id"]
    last = _decide(brain, "Cache: disable caching", supersedes=middle)["decision_id"]

    for old, successor in ((first, middle), (middle, last)):
        record = brain.ok("read", old)
        assert record["superseded_by"] == successor
        assert record["replaced_by"] == {"id": last, "choice": "Cache: disable caching"}
    current = brain.ok("read", last)
    assert current["superseded_by"] is None
    assert "replaced_by" not in current


def test_old_research_points_to_the_decision_in_force(brain):
    rep = _reviewed_report(brain, "Strength .4 looks right in both profiles.")
    d1 = _decide(brain, "Retinex strength: .4 in both profiles", reports=[rep])["decision_id"]
    d2 = _decide(brain, "Retinex strength: .2 in both profiles", supersedes=d1)["decision_id"]
    d3 = _decide(brain, "Retinex strength: 0 in GZW, Arc unchanged", supersedes=d2)["decision_id"]

    cited = brain.ok("read", rep)["cited_by_decisions"]
    assert [c["id"] for c in cited] == [d1]
    assert cited[0]["replaced_by"]["id"] == d3  # the end of the chain, not the next link

    items = {i["id"]: i for i in brain.ok("search", "retinex strength", "--project", "fx", "--limit", "20")["items"]}
    assert items[rep]["label"] == "outdated"
    assert [d["id"] for d in items[rep]["replaced_by"]] == [d3]
    assert items[d1]["label"] == "superseded" and items[d1]["replaced_by"]["id"] == d3
    assert "label" not in items[d3]
    order = list(items)
    assert order.index(d3) < order.index(rep)  # outdated findings rank below the decision in force

    text = brain.run("search", "retinex strength", "--project", "fx").stdout
    assert f"[outdated]  {rep}" in text and f"now in force: {d3}" in text


def test_finding_with_an_active_citing_decision_is_not_outdated(brain):
    rep = _reviewed_report(brain, "Strength .4 looks right.")
    _decide(brain, "Retinex strength: .4", reports=[rep])
    item = next(i for i in brain.ok("search", "retinex", "--project", "fx")["items"] if i["id"] == rep)
    assert "label" not in item and "replaced_by" not in item


def test_same_subject_is_asked_about_even_with_no_other_words_in_common(brain):
    old = _decide(brain, "Job queue: Huey with SQLite storage")["decision_id"]
    _decide(brain, "Job runner: cron on the host")  # another subject, one word in common: recorded
    err = _decide(brain, "job  QUEUE: Redis", code=4)["error"]
    similar = err["details"]["similar_active_decisions"]
    assert [d["id"] for d in similar] == [old] and similar[0]["same_subject"] is True


def test_subject_parsing():
    from mima.decisions import subject

    assert subject("Retinex strength: GZW 0") == "retinex strength"
    assert subject("Use Huey with SQLite storage") is None
    assert subject("Time 12:30 is fine") is None  # no space after the colon
    assert subject("Add `mima wait`: polls") is None  # code before the colon is not a subject
    assert subject("one two three four five six seven: x") is None  # too long for a subject


def test_prompt_asks_for_the_conclusion_as_summary(brain):
    prompt = brain.ask("fx", "What strength should the Retinex pass use?")["paste_ready_prompt"]
    assert "Mima-Summary: <one sentence stating the conclusion itself, not the topic>" in prompt


def test_tag_search_finds_decisions_by_subject_and_cited_reports(brain):
    rep = _reviewed_report(brain, "Strength .4 looks right.\n\nMima-Tags: retinex, tonemapping")
    dec = _decide(brain, "Retinex strength: .4", reports=[rep])["decision_id"]
    loose = _decide(brain, "Job queue: Huey")["decision_id"]  # no reports: its subject is its tag

    item = next(i for i in brain.ok("search", "strength", "--project", "fx")["items"] if i["id"] == dec)
    assert item["tags"] == ["retinex-strength", "retinex", "tonemapping"]
    found = [i["id"] for i in brain.ok("search", "retinex", "--project", "fx", "--tag", "tonemapping")["items"]]
    assert dec in found and rep in found
    found = [i["id"] for i in brain.ok("search", "huey", "--project", "fx", "--tag", "Job queue")["items"]]
    assert found == [loose]


def test_decision_takes_the_tags_a_later_review_gives_its_report(brain):
    q = brain.ask("fx", "What strength should the Retinex pass use?")
    rep = brain.import_file(f"{q['request_id']}.md", f"Mima-Request: {q['request_id']}\n\nUse .4.\n")["report_id"]
    dec = _decide(brain, "Retinex strength: .4", reports=[rep])["decision_id"]
    brain.ok("decision", "review", rep, "--input", str(FIXTURES / "review-digest.json"), "--tag", "halo",
             "--actor", "claude")
    found = [i["id"] for i in brain.ok("search", "retinex", "--project", "fx", "--tag", "halo")["items"]]
    assert dec in found


def test_upgrade_tags_decisions_recorded_before(brain):
    import sqlite3

    dec = _decide(brain, "Retinex strength: .4")["decision_id"]
    raw = sqlite3.connect(brain.db)
    raw.execute("UPDATE search_items SET tags_json = '[]' WHERE item_key = ?", (dec,))
    raw.execute("PRAGMA user_version = 2")
    raw.commit()
    raw.close()
    found = [i["id"] for i in brain.ok("search", "retinex", "--project", "fx", "--tag", "retinex-strength")["items"]]
    assert found == [dec]
