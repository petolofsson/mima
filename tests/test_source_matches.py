"""Find reviewed source text independently of digest ranking."""

import json
import sqlite3

from mima import mcp


def reviewed(brain, project, body, tag="backup"):
    req = brain.ask(project, "How should we store files?")
    rep = brain.import_file("answer.md", brain.report_text(req["marker_line"], body))["report_id"]
    brain.ok("decision", "review", rep, "--finding", "Use snapshots", "--tag", tag)
    return rep


def test_source_only_search_is_untrusted_and_readable_in_cli_and_mcp(brain):
    rep = reviewed(brain, "alpha", "## Archive\n" + "ø🙂" * 8000 + " Do not use nocturnal glaciers")
    args = ("search", "nocturnal glacier", "--project", "alpha")
    result = brain.ok(*args)
    assert result["count"] == 0 and result["items"] == []
    hit, = result["source_matches"]
    assert hit["report_id"] == rep and hit["scope"] == "project:alpha"
    assert hit["trust"] == result["trust"] == "untrusted_evidence"
    assert hit["heading"] == "## Archive"
    page = brain.ok("read", rep, "--offset", str(hit["offset"]))
    assert "Do not use nocturnal glaciers" in page["content"]
    text = brain.run(*args).stdout
    assert "no results" not in text and f"mima read {rep} --offset {hit['offset']}" in text
    assert "BEGIN EVIDENCE" in text and "END EVIDENCE" in text
    reply = mcp._call_tool("mima_search", {"query": args[1], "project": "alpha"}, db=str(brain.db))
    assert json.loads(reply["content"][0]["text"]) == result


def test_source_scope_tags_types_preamble_and_no_heading(brain):
    one = reviewed(brain, "alpha", "é fieldtrip glaciers\n## Below\nNothing")
    two = reviewed(brain, "alpha", "fieldtrip glaciers", "other")
    reviewed(brain, "beta", "## Topic\nfieldtrip glaciers")
    general = reviewed(brain, None, "## Topic\nfieldtrip glaciers")

    def hits(*args):
        data = brain.ok("search", "fieldtrip glacier", *args)
        return {r["report_id"] for r in data.get("source_matches", [])}

    assert hits("--project", "alpha") == {one, two}
    assert hits("--project", "alpha", "--tag", "backup") == {one}
    assert hits("--project", "alpha", "--type", "finding") == {one, two}
    assert hits("--scope", "general") == {general}
    assert not hits("--type", "decision") and not hits("--type", "report")
    assert not hits("--tag", "unknown")
    assert "source_matches" not in brain.ok("search", "--tag", "backup")
    assert "source_matches" not in brain.ok("search", "snapshots", "--scope", "all")
    assert "source_matches" not in brain.ok("search", "fieldtrip unmatched")
    assert "source_matches" not in brain.ok("search", "fieldtrip below")
    assert "source_matches" not in brain.ok("search", "fieldtrip OR unmatched")
    with sqlite3.connect(brain.db) as db:
        # The existing v6 section index has no preamble entry.
        assert db.execute("SELECT min(char_offset) FROM report_sections WHERE report_id=?", (one,)).fetchone()[0] > 0


def test_source_matches_preserve_full_primary_results_and_outdated_links(brain):
    old = reviewed(brain, "alpha", "## A\nIceberg\n## B\nIceberg")
    dec = brain.ok("decision", "add", "--project", "alpha", "--choice", "Archive: old",
                   "--rationale", "audit", "--report", old)["decision_id"]
    new = brain.ok("decision", "add", "--project", "alpha", "--choice", "Archive: iceberg",
                   "--rationale", "updated", "--supersedes", dec)["decision_id"]
    args = ("search", "iceberg", "--project", "alpha")
    result = brain.ok(*args, "--limit", "1")
    assert result["count"] == 1 and result["items"][0]["id"] == new
    hit, = result["source_matches"]
    assert hit["report_id"] == old and hit["label"] == "outdated"
    assert [d["id"] for d in hit["replaced_by"]] == [new]
    for i in range(4):
        reviewed(brain, "alpha", f"## Fresh {i}\nIceberg\n## Second\nIceberg")
    hits = brain.ok(*args)["source_matches"]
    assert len({h["report_id"] for h in hits}) == len(hits) == 3
    assert all("label" not in h for h in hits)
    assert len(brain.ok(*args, "--limit", "1")["source_matches"]) == 1


def test_pointers_are_sanitised_and_never_repeat_ranked_reports(brain):
    rep = reviewed(brain, "alpha", "## ![pic](https://bad.example/pixel)\n\x1b[31m Glaciers and snapshots")
    hit, = brain.ok("search", "glaciers")["source_matches"]
    assert hit["report_id"] == rep
    assert "bad.example" not in hit["heading"]
    assert "bad.example" not in brain.run("search", "glaciers").stdout
    primary = brain.ok("search", "snapshots")
    assert primary["items"][0]["id"] == rep
    assert "source_matches" not in primary


def test_legacy_preamble_offset_uses_decoded_characters(brain):
    text = "\ufeff" + "漢字🎵" * 4000 + "  nocturnal glaciers\r\n# Later\nData"
    rep = brain.import_file("intro.md", text, "--project", "alpha")["report_id"]
    brain.ok("decision", "review", rep, "--finding", "Checked")
    hit, = brain.ok("search", "nocturnal glaciers")["source_matches"]
    assert hit["offset"] == text.index("nocturnal") - 1 - 200
    assert "nocturnal" in brain.ok("read", rep, "--offset", str(hit["offset"]))["content"]


def test_nearby_words_beat_scattered_mentions_within_same_trust_tier(brain):
    reviewed(brain, "alpha", "## Iceberg\n" + "water " * 60 + "glacier")
    near = reviewed(brain, "alpha", "## Ice\nIceberg near a glacier " + "water " * 400)
    result = brain.ok("search", "iceberg glacier", "--limit", "1", "--project", "alpha")
    hit, = result["source_matches"]
    assert hit["report_id"] == near
