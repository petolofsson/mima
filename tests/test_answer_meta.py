"""Answers describe themselves: `Mima-Summary:` and `Mima-Tags:` lines, read at import."""

from __future__ import annotations

from mima.markers import answer_meta, clean_tags, raw_excerpt

QUESTION = "Which background job queue should project alpha use?"
ANSWER = """# Queue choice

Use Huey with its SQLite backend until a second worker host is needed. Celery adds a broker,
a result store and many settings this project does not need yet.

**Mima-Summary:** Use Huey on SQLite now; move to Celery only with several worker hosts.
- `Mima-Tags:` Job Queue, #huey, sqlite; celery
"""


def test_answer_meta_is_lenient_and_ignores_placeholders():
    meta = answer_meta(ANSWER)
    assert meta["summary"] == "Use Huey on SQLite now; move to Celery only with several worker hosts."
    assert meta["tags"] == ["job-queue", "huey", "sqlite", "celery"]
    # The prompt's own placeholder lines (an echoed prompt) are not a summary.
    assert answer_meta("Mima-Summary: <one sentence>\nMima-Tags: <3-6 tags>") == {"summary": None, "tags": []}
    assert answer_meta("no lines here") == {"summary": None, "tags": []}
    # The last occurrence wins; long summaries are cut; at most 8 tags.
    meta = answer_meta("Mima-Summary: first\nMima-Summary: " + "x" * 500 + "\nMima-Tags: " + ",".join("abcdefghij"))
    assert meta["summary"].startswith("xxx") and len(meta["summary"]) == 300
    assert meta["tags"] == list("abcdefgh")
    assert clean_tags(["C++", "Node.js", "  ", "a b", "A-B"]) == ["c++", "node.js", "a-b"]
    # Excerpts leave the lines out: the summary is shown on its own.
    assert "Mima-Summary" not in raw_excerpt(ANSWER) and "Mima-Tags" not in raw_excerpt(ANSWER)


def test_summary_and_tags_flow_through_inbox_search_and_review(brain):
    q = brain.ask("alpha", QUESTION)
    assert "Mima-Summary: <" in q["paste_ready_prompt"]
    assert q["reuse_tags"] == [] and "reuse where they fit" not in q["paste_ready_prompt"]
    rep = brain.ok("import", "--request", q["request_id"], "-", "--yes", input=ANSWER)["report_id"]

    item = brain.ok("next", "--project", "alpha")["unreviewed"][0]
    assert item["summary"].startswith("Use Huey on SQLite") and item["tags"] == ["job-queue", "huey", "sqlite", "celery"]
    read = brain.ok("read", rep)
    assert read["summary_source"] == "answer" and read["tags_source"] == "answer"

    # Tags are searchable, and --tag filters on them.
    hits = brain.ok("search", "celery", "--project", "alpha")["items"]
    assert hits[0]["id"] == rep and hits[0]["summary"].startswith("Use Huey") and "huey" in hits[0]["tags"]
    assert [i["id"] for i in brain.ok("search", "--project", "alpha", "--tag", "huey")["items"]] == [rep]

    # The next prompt in the project offers the tags already in use.
    q2 = brain.ask("alpha", "How should alpha schedule nightly jobs?")
    assert set(q2["reuse_tags"]) >= {"huey", "sqlite"}
    assert "reuse where they fit: " in q2["paste_ready_prompt"]
    # ... but not in another project.
    assert brain.ask("beta", "Anything?")["reuse_tags"] == []

    # A review can correct both; without them it keeps the answer's own.
    brain.ok("decision", "review", rep, "--finding", "Huey is enough for one host.")
    assert brain.ok("read", rep)["summary_source"] == "answer"
    brain.ok("decision", "review", rep, "--finding", "Huey is enough for one host.",
             "--summary", "Huey now, Celery later.", "--tag", "Queues", "--tag", "huey")
    read = brain.ok("read", rep)
    assert read["summary"] == "Huey now, Celery later." and read["summary_source"] == "review"
    assert read["tags"] == ["queues", "huey"] and read["tags_source"] == "review"
    assert read["digest"]["summary"] == "Huey now, Celery later."
    hit = brain.ok("search", "queues", "--project", "alpha")["items"][0]
    assert hit["id"] == rep and hit["item_type"] == "finding" and hit["summary"] == "Huey now, Celery later."
    brain.fail(1, "decision", "review", rep, "--finding", "x", "--summary", "y" * 301)


def test_a_copied_prompt_with_reuse_tags_is_still_an_echo(brain):
    q = brain.ask("alpha", QUESTION)
    brain.ok("import", "--request", q["request_id"], "-", "--yes", input=ANSWER)
    q2 = brain.ask("alpha", "Which cron scheduler should alpha use for nightly jobs?")
    assert q2["reuse_tags"]
    err = brain.fail(4, "import", "--request", q2["request_id"], "-", "--yes", input=q2["paste_ready_prompt"])
    assert "looks like your prompt" in err["error"]["message"]


def test_ask_shows_research_done_before(brain):
    q = brain.ask("alpha", QUESTION)
    rep = brain.ok("import", "--request", q["request_id"], "-", "--yes", input=ANSWER)["report_id"]
    again = brain.ask("alpha", "Which job queue should alpha use: Huey or Celery?")
    ids = [h["id"] for h in again["researched_before"]]
    assert rep in ids
    hit = again["researched_before"][ids.index(rep)]
    assert hit["summary"].startswith("Use Huey")
    # Unrelated questions and other projects show nothing.
    assert brain.ask("alpha", "How do I rotate the TLS certificates?")["researched_before"] == []
    assert brain.ask("beta", "Which job queue should beta use?")["researched_before"] == []
