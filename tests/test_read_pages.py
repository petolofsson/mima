"""Long reports come back in pages an agent can take whole, and nothing is lost between pages."""

from __future__ import annotations

import base64

from mima.research import PAGE_CHARS


def long_answer(req: str) -> str:
    """About 30 pages of text: far more than one page of `mima read`."""
    lines = [f"Line {i}: a sentence of research about short ids, ÅÄÖ and emoji 🧠." for i in range(1500)]
    return f"Mima-Request-Start: {req}\n\n" + "\n".join(lines) + "\n\nMima-Summary: Long.\nMima-Tags: pages\n"


def import_long(brain) -> tuple[str, str]:
    req = brain.ask(None, "How long can an answer be?")["request_id"]
    text = long_answer(req)
    rep = brain.import_file("long.md", text)["report_id"]
    return rep, text


def test_pages_join_up_to_the_whole_report(brain):
    rep, text = import_long(brain)
    assert len(text) > 4 * PAGE_CHARS
    pieces, offset = [], 0
    while True:
        page = brain.ok("read", rep, "--offset", str(offset))
        assert page["content_chars"] == len(text) and page["offset"] == offset
        assert len(page["content"]) <= PAGE_CHARS
        pieces.append(page["content"])
        if page["next_offset"] is None:
            assert page["next_command"] is None
            break
        assert page["next_command"] == f"mima read {rep} --offset {page['next_offset']} --json"
        assert page["content"].endswith("\n")  # pages end at a line break, not mid-line
        offset = page["next_offset"]
    assert len(pieces) > 4
    assert "".join(pieces) == text


def test_a_short_report_is_one_page(brain):
    req = brain.ask(None, "Is a short answer one page?")["request_id"]
    text = brain.report_text(f"Mima-Request: {req}", "## Findings\n\nYes.\n")
    rep = brain.import_file("short.md", text)["report_id"]
    page = brain.ok("read", rep)
    assert page["content"] == text and page["next_offset"] is None
    assert page["content_chars"] == len(text)


def test_text_output_says_how_to_get_the_next_page(brain):
    rep, _ = import_long(brain)
    r = brain.run("read", rep)
    assert r.exit_code == 0, r.stdout + r.stderr
    assert f"mima read {rep} --offset " in r.stdout
    last = brain.ok("read", rep, "--offset", str(brain.ok("read", rep)["content_chars"] - 10))
    assert last["next_offset"] is None


def test_raw_is_always_whole(brain):
    rep, text = import_long(brain)
    page = brain.ok("read", rep, "--raw")
    assert base64.b64decode(page["raw_base64"]).decode("utf-8") == text
    assert page["content"] == text and page["next_offset"] is None
    brain.fail(2, "read", rep, "--raw", "--offset", "5")


def test_bad_offsets_are_refused(brain):
    rep, text = import_long(brain)
    brain.fail(1, "read", rep, "--offset", str(len(text) + 1))
    brain.fail(1, "read", rep, "--offset", "-1")
    req = brain.ask(None, "Do requests page?")["request_id"]
    brain.fail(1, "read", req, "--offset", "5")


def sectioned_answer(req: str) -> str:
    """A long answer with headings, one heading-like line inside a code block, and deep subsections."""
    filler = "\n".join(f"A line of findings number {i}." for i in range(300)) + "\n"
    return (f"Mima-Request-Start: {req}\n\n# Report\n\n## Locking\n\n" + filler
            + "```sh\n## not a heading, a shell comment\n```\n\n### Lock files ###\n\n" + filler
            + "## Paging\n\n" + filler + "\nMima-Summary: Sections.\nMima-Tags: pages\n")


def test_first_page_of_a_long_report_has_an_outline_to_jump_to(brain):
    req = brain.ask(None, "Which sections does the answer have?")["request_id"]
    text = sectioned_answer(req)
    rep = brain.import_file("sections.md", text)["report_id"]
    first = brain.ok("read", rep)
    assert [e["heading"] for e in first["outline"]] == ["# Report", "## Locking", "### Lock files", "## Paging"]
    for entry in first["outline"]:
        section = brain.ok("read", rep, "--offset", str(entry["offset"]))
        assert section["content"].startswith(entry["heading"].split(" ", 1)[0] + " ")
        assert "outline" not in section or entry["offset"] == 0
    assert "outline" not in brain.ok("read", rep, "--offset", str(first["next_offset"]))
    r = brain.run("read", rep)
    assert "outline:" in r.stdout and "## Paging" in r.stdout


def test_a_short_report_has_no_outline(brain):
    req = brain.ask(None, "Short?")["request_id"]
    rep = brain.import_file("short.md", brain.report_text(f"Mima-Request: {req}", "## Findings\n\nYes.\n"))["report_id"]
    assert "outline" not in brain.ok("read", rep)


def test_outline_drops_deep_levels_first_to_stay_small():
    from mima.research import outline

    body = "".join(f"## Part {i}\n\n" + "".join(f"### Detail {i}.{j}\n\ntext\n\n" for j in range(10))
                   for i in range(20))
    items = outline(body)
    assert [e["heading"] for e in items] == [f"## Part {i}" for i in range(20)]
    assert all(body[e["offset"]:].startswith(e["heading"]) for e in items)
    assert len(outline(body, limit=200)) < 20  # still too long at the top level: the list is cut


def test_read_outline_and_section(brain):
    req = brain.ask("alpha", "Sections?")["request_id"]
    body = (
        "# Overview\n\nIntro text.\n\n"
        "## Latency Benchmarks\n\nP95 is 12ms.\n\n"
        "### Cold Start\n\n400ms on first load.\n\n"
        "## Conclusion\n\nShip it.\n"
    )
    rep = brain.import_file("sec.md", brain.report_text(f"Mima-Request: {req}", body))["report_id"]

    out = brain.ok("read", rep, "--outline")
    assert out["content"] == ""
    assert out["next_offset"] is None
    assert [e["heading"] for e in out["outline"]] == [
        "# Overview", "## Latency Benchmarks", "### Cold Start", "## Conclusion"
    ]
    assert "outline:" in brain.run("read", rep, "--outline").stdout

    sec = brain.ok("read", rep, "--section", "latency")
    assert sec["section"] == "## Latency Benchmarks"
    assert "P95 is 12ms." in sec["content"]
    assert "### Cold Start" in sec["content"]  # includes nested subsection
    assert "## Conclusion" not in sec["content"]  # stops before next <= level heading

    brain.fail(3, "read", rep, "--section", "nonexistent")
    brain.fail(2, "read", rep, "--raw", "--outline")
    brain.fail(2, "read", rep, "--outline", "--section", "Overview")
    brain.fail(1, "read", req, "--outline")


def test_virtual_outline_fallback_for_unheaded_reports():
    from mima.research import outline

    body = ("line of log output\n" * 300)  # ~5,700 chars, no Markdown headings
    chunks = outline(body)
    assert len(chunks) >= 2
    assert chunks[0] == {"heading": "Part 1", "offset": 0}
    assert chunks[1]["heading"] == "Part 2" and chunks[1]["offset"] > 0
