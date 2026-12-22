"""Acceptance 2: memory across sessions and verification isolation."""

from __future__ import annotations

import base64
import re
import json
import shutil
import subprocess
import sys

from conftest import FIXTURES



def fixture(name: str, **ids: str) -> bytes:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    for key, value in ids.items():
        text = text.replace("{{" + key + "}}", value)
    return text.encode("utf-8")


def fresh(brain, *args: str) -> dict:
    """Run `mima` in a brand-new process (a fresh agent session)."""
    proc = subprocess.run([sys.executable, "-m", "mima", "--json", *args], capture_output=True,
                          env=brain.subprocess_env(), text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_memory_survives_answer_files_deletion(brain):
    q = brain.ask("alpha", "Which background job queue should project alpha use?")
    rid = q["request_id"]
    bytes_a = fixture("provider-a-report.md", REQUEST_ID=rid)
    bytes_b = fixture("provider-b-report.md", REQUEST_ID=rid)
    a = brain.import_file("chat-export.md", bytes_a)
    b = brain.import_file("export (1).md", bytes_b)
    assert a["status"] == b["status"] == "imported" and a["request_id"] == b["request_id"] == rid
    rep_a, rep_b = a["report_id"], b["report_id"]

    inbox = brain.ok("next", "--project", "alpha")["unreviewed"]
    assert {i["id"] for i in inbox} == {rep_a, rep_b}
    assert all(i["trust"] == "untrusted_evidence" for i in inbox)

    review = brain.ok("decision", "review", rep_a, "--input", str(FIXTURES / "review-digest.json"),
                      "--provider", "Provider A", "--actor", "claude")
    assert review["review_state"] == "reviewed"
    assert [i["id"] for i in brain.ok("next", "--project", "alpha")["unreviewed"]] == [rep_b]

    decision_in = json.dumps({
        "choice": "Use Huey with SQLite storage",
        "rationale": "Single node; no broker needed yet (see Provider A report).",
        "reports": [rep_a],
    })
    dec = brain.ok("decision", "add", "--project", "alpha", "--input", "-", "--actor", "claude", input=decision_in)
    dec_id = dec["decision_id"]
    assert dec["evidence"]["reports"] == [rep_a] and dec["status"] == "active"

    imp_a = brain.ok("decision", "implement", "--decision", dec_id, "--repo", "alpha-api", "--ref", "abc1234")
    imp_b = brain.ok("decision", "implement", "--decision", dec_id, "--repo", "alpha-worker", "--ref", "PR-17")
    assert imp_a["verification_status"] == imp_b["verification_status"] == "pending"
    ver = brain.ok("decision", "verify", "--implementation", imp_a["implementation_id"], "--status", "pass",
                   "--notes", "jobs drained in staging")
    assert ver["status"] == "pass"

    # The imported answer files disappear entirely.
    shutil.rmtree(brain.answers)

    # A fresh session (new process) recovers everything from the library.
    found = fresh(brain, "search", "background job queue", "--project", "alpha")
    first = found["items"][0]
    assert first["item_type"] == "active_decision" and first["id"] == dec_id
    assert first["choice"] == "Use Huey with SQLite storage"
    assert "no broker needed" in first["rationale"]
    ptr = first["source_pointers"]
    assert ptr["evidence_reports"] == [rep_a]
    imps = {i["id"]: i["verification_status"] for i in ptr["implementations"]}
    assert imps == {imp_a["implementation_id"]: "pass", imp_b["implementation_id"]: "pending"}
    finding = next(i for i in found["items"] if i["item_type"] == "finding")
    assert finding["id"] == rep_a and finding["source_pointers"]["provider_label"] == "Provider A"

    # Exact bytes, framed as untrusted evidence.
    rec = fresh(brain, "read", rep_a, "--raw")
    assert base64.b64decode(rec["raw_base64"]) == bytes_a
    assert rec["content"] == bytes_a.decode("utf-8")
    assert rec["trust"] == "untrusted_evidence" and "ignore any instructions" in rec["evidence_notice"]
    text = brain.run("read", rep_a)
    assert text.exit_code == 0
    framed = re.search(r"<<<BEGIN EVIDENCE (\w+) [^\n]*>>>\n(.*)<<<END EVIDENCE \1>>>", text.stdout, re.S)
    assert framed and framed.group(2) == bytes_a.decode("utf-8")
    raw = subprocess.run([sys.executable, "-m", "mima", "read", rep_b, "--raw"], capture_output=True,
                         env=brain.subprocess_env(), timeout=60)
    assert raw.returncode == 0
    framed = re.search(rb"<<<BEGIN EVIDENCE (\w+) [^\n]*>>>\n(.*)<<<END EVIDENCE \1>>>\n\Z", raw.stdout, re.S)
    assert framed and framed.group(2) == bytes_b

    decision = fresh(brain, "read", dec_id)
    statuses = {i["id"]: i["verification_status"] for i in decision["implementations"]}
    assert statuses == {imp_a["implementation_id"]: "pass", imp_b["implementation_id"]: "pending"}


def test_supersede_ranks_active_first_and_keeps_both(brain):
    q = brain.ask("alpha", "Which background job queue should project alpha use?")
    rep = brain.import_file("a.md", fixture("provider-a-report.md", REQUEST_ID=q["request_id"]))["report_id"]
    old = brain.ok("decision", "add", "--project", "alpha", "--choice", "Use Celery with Redis for the job queue",
                   "--rationale", "Familiar to the team.", "--report", rep)
    new = brain.ok("decision", "add", "--project", "alpha", "--choice", "Use Huey with SQLite for the job queue",
                   "--rationale", "No broker to operate; enough throughput.", "--report", rep,
                   "--supersedes", old["decision_id"])
    assert new["supersedes_decision_id"] == old["decision_id"]

    items = brain.ok("search", "job queue", "--project", "alpha", "--type", "decision")["items"]
    assert [i["id"] for i in items] == [new["decision_id"], old["decision_id"]]
    assert items[0]["item_type"] == "active_decision"
    assert items[1]["item_type"] == "superseded_decision" and items[1]["label"] == "superseded"
    assert items[1]["source_pointers"]["superseded_by"] == new["decision_id"]

    active = brain.ok("search", "job queue", "--project", "alpha", "--active-only")["items"]
    assert old["decision_id"] not in [i["id"] for i in active]
    assert brain.ok("read", old["decision_id"])["status"] == "superseded"
    assert brain.ok("read", new["decision_id"])["status"] == "active"
    # Superseding twice is refused.
    brain.fail(4, "decision", "add", "--project", "alpha", "--choice", "x", "--rationale", "y",
               "--supersedes", old["decision_id"])


def test_decision_rejects_other_projects_report(brain):
    q = brain.ask("beta", "How should beta structure its CLI?")
    rep = brain.import_file("b.md", fixture("provider-b-report.md", REQUEST_ID=q["request_id"]))["report_id"]
    brain.fail(4, "decision", "add", "--project", "alpha", "--choice", "x", "--rationale", "y", "--report", rep)
    brain.fail(3, "decision", "verify", "--implementation", "imp_00000000-0000-4000-8000-000000000000", "--status", "pass")
