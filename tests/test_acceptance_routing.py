"""Acceptance 1: answers reach the right request without manual routing."""

from __future__ import annotations

import hashlib

from conftest import FIXTURES


def fixture(name: str, **ids: str) -> bytes:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    for key, value in ids.items():
        text = text.replace("{{" + key + "}}", value)
    return text.encode("utf-8")


def digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inbox_ids(brain, project):
    return [i["id"] for i in brain.ok("next", "--project", project)["unreviewed"]]


def test_import_follows_the_marker(brain):
    dl = brain.answers
    alpha = brain.ask("alpha", "Which background job queue should project alpha use?")
    beta = brain.ask("beta", "How should beta structure its CLI?")
    assert alpha["marker_line"] == f"Mima-Request-Start: {alpha['request_id']}"
    assert alpha["marker_line"] in alpha["paste_ready_prompt"]

    # Each answer goes to the request its marker names; no --request needed.
    b = brain.import_file("export-1.md", fixture("provider-b-report.md", REQUEST_ID=beta["request_id"]))
    assert b["project_slug"] == "beta" and b["request_id"] == beta["request_id"]
    # An export with the prompt echoed above the answer (marker twice) still routes.
    a = brain.import_file("chat-response.md", fixture("echoed-prompt-report.md", REQUEST_ID=alpha["request_id"]))
    assert a["project_slug"] == "alpha" and a["request_id"] == alpha["request_id"]

    # Answers that must never be imported: conflicting markers, an unknown request, or a marker
    # that disagrees with --request.
    refused = {
        dl / "merged.md": (4, fixture("conflicting-markers.md", REQUEST_ID=alpha["request_id"],
                                      OTHER_REQUEST_ID=beta["request_id"])),
        dl / "unknown.md": (3, fixture("provider-b-report.md", REQUEST_ID="req_00000000-0000-4000-8000-000000000000")),
    }
    for path, (code, data) in refused.items():
        path.write_bytes(data)
        brain.fail(code, "import", str(path), "--yes")
    brain.fail(4, "import", str(dl / "export-1.md"), "--request", alpha["request_id"], "--yes")
    brain.fail(4, "import", str(dl / "export-1.md"), "--project", "alpha", "--yes")

    alpha_inbox = brain.ok("next", "--project", "alpha")["unreviewed"]
    beta_inbox = brain.ok("next", "--project", "beta")["unreviewed"]
    assert [i["id"] for i in alpha_inbox] == [a["report_id"]]
    assert [i["id"] for i in beta_inbox] == [b["report_id"]]
    assert brain.ok("next", "--scope", "general")["unreviewed"] == []  # nothing leaked into general
    assert len(brain.ok("next")["unreviewed"]) == 2

    # Imported and refused files are untouched on disk.
    for path, (_, data) in refused.items():
        assert path.read_bytes() == data
    assert (dl / "export-1.md").read_bytes() == fixture("provider-b-report.md", REQUEST_ID=beta["request_id"])


def test_recovery_and_dedupe(brain):
    dl = brain.answers
    alpha = brain.ask("alpha", "Which background job queue should project alpha use?")
    rid = alpha["request_id"]

    missing = dl / "export-2.md"
    missing.write_bytes(fixture("missing-marker-export.md"))
    original = missing.read_bytes()

    # Without --yes in --json mode: refusal (exit 4), nothing imported, target shown.
    refused = brain.fail(4, "import", str(missing), "--request", rid)
    assert refused["error"]["details"]["target"]["request_id"] == rid
    assert brain.ok("next", "--project", "alpha")["unreviewed"] == []

    # Interactive decline also imports nothing.
    r = brain.run("import", str(missing), "--request", rid, input="n\n")
    assert r.exit_code == 4 and "project:alpha" in r.stdout

    rec = brain.ok("import", str(missing), "--request", rid, "--yes")
    assert rec["status"] == "imported" and rec["target"]["project_slug"] == "alpha"
    assert missing.read_bytes() == original  # never modified

    # Identical bytes: deduplicated, also under a new name.
    again = brain.ok("import", str(missing), "--request", rid, "--yes")
    assert again["status"] == "duplicate" and again["report_id"] == rec["report_id"]
    first = brain.import_file("routed.md", fixture("provider-a-report.md", REQUEST_ID=rid))
    assert first["status"] == "imported"
    dup = brain.import_file("routed-copy.md", fixture("provider-a-report.md", REQUEST_ID=rid))
    assert dup["status"] == "duplicate" and dup["report_id"] == first["report_id"]

    # Modified bytes: a second report.
    with (dl / "routed.md").open("ab") as fh:
        fh.write(b"\n## Addendum\n\nOne more finding.\n")
    mod = brain.ok("import", str(dl / "routed.md"), "--yes")
    assert mod["status"] == "imported" and mod["report_id"] != first["report_id"]
    missing.write_bytes(original + b"\nEdited.\n")
    mod2 = brain.ok("import", str(missing), "--request", rid, "--yes")
    assert mod2["status"] == "imported" and mod2["report_id"] != rec["report_id"]

    assert len(brain.ok("next", "--project", "alpha")["unreviewed"]) == 4


def test_unknown_request_and_standalone_import(brain):
    f = brain.answers / "notes.md"
    f.write_bytes(fixture("missing-marker-export.md"))
    brain.fail(3, "import", str(f), "--request", "req_00000000-0000-4000-8000-000000000000", "--yes")
    # Stored as scope_type 'personal', shown as general.
    personal = brain.ok("import", str(f), "--scope", "general", "--yes", "--provider", "Provider A")
    assert personal["target"]["scope"] == "general" and personal["scope_type"] == "personal"
    assert [i["id"] for i in brain.ok("next", "--scope", "general")["unreviewed"]] == [personal["report_id"]]
    again = brain.ok("import", str(f), "--yes")
    assert again["target"]["scope"] == "general"
    proj = brain.ok("import", str(f), "--project", "gamma", "--yes")
    assert proj["status"] == "imported"
    assert inbox_ids(brain, "gamma") == [proj["report_id"]]
