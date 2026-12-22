"""Check CLI examples in the README, setup guide and reference, plus the checklist and agent routine."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import click

from mima import demo
from mima.agent import render_routine
from mima.cli import cli

ROOT = Path(__file__).resolve().parent.parent
GLOBAL_OPTS = {"--db", "--json", "--actor", "--help", "-h", "--version"}


def test_mima_entry_point():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "mima-memory"
    assert project["scripts"] == {"mima": "mima.cli:main"}


def readme_commands() -> list[list[str]]:
    text = "".join((ROOT / name).read_text(encoding="utf-8")
                   for name in ("README.md", "SETUP.md", "docs/reference.md"))
    cmds = []
    for block in re.findall(r"```sh\n(.*?)```", text, flags=re.S):
        joined = block.replace("\\\n", " ")
        for line in joined.splitlines():
            tokens = shlex.split(line, comments=True)
            if tokens and tokens[0] == "mima":
                cmds.append(tokens[1:])
    return cmds


def resolve(args: list[str]) -> tuple[click.Command, list[str]]:
    cmd: click.Command = cli
    rest = list(args)
    while isinstance(cmd, click.Group) and rest and not rest[0].startswith("-"):
        sub = cmd.get_command(click.Context(cmd), rest[0])
        if sub is None:
            break
        cmd, rest = sub, rest[1:]
    return cmd, rest


def test_readme_uses_only_implemented_syntax():
    cmds = readme_commands()
    assert len(cmds) > 25
    seen = set()
    for args in cmds:
        cmd, rest = resolve(args)
        assert cmd is not cli, args
        seen.add(cmd.name)
        known = {o for p in cmd.params for o in (*p.opts, *p.secondary_opts)}
        choices = {p.opts[0]: p.type.choices for p in cmd.params
                   if isinstance(p, click.Option) and isinstance(p.type, click.Choice)}
        for i, tok in enumerate(rest):
            if tok.startswith("--"):
                assert tok in known | GLOBAL_OPTS, (args, tok)
                if tok in choices:
                    assert rest[i + 1] in choices[tok], (args, tok, rest[i + 1])
    assert {"ask", "import", "next", "read", "search", "add", "implement", "verify", "review",
            "link", "unlink", "project", "agent", "backup", "restore"} <= seen


def test_live_browser_checklist_is_honest():
    text = (ROOT / "docs" / "live-browser-checklist.md").read_text(encoding="utf-8")
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in text.splitlines()
            if ln.startswith("|")]
    header, sep, *body = rows
    assert header == ["Browser & Mode", "Marker Survived", "Download Detected", "Request Matched",
                      "Fresh-Session Retrieved", "Manual Fallback Needed", "Status"]
    assert all(set(c) <= {"-", ":"} for c in sep)
    names = [r[0] for r in body]
    assert {"Firefox — Provider A", "Firefox — Provider B"} <= set(names)
    assert len(names) == len(set(names))
    for r in body:
        assert len(r) == 7, r
        assert all(r[1:]), r  # no blank cells
        assert r[6] in {"pending", "pass", "fail"}, r
        if r[6] == "pending":  # an untested row is pending in every column
            assert all(cell == "pending" for cell in r[1:]), r
        if r[6] == "pass":  # a pass needs every check actually done
            assert "pending" not in r[1:6], r


def test_orchestrator_doc_matches_installed_routine():
    text = (ROOT / "docs" / "orchestrator-instructions.md").read_text(encoding="utf-8")
    assert render_routine() in text
    assert "mima setup agent\n" in text


def test_demo_runs_end_to_end(tmp_path):
    result = demo.run(tmp_path / "demo")
    assert result["counts"]["reports"] == 2 and result["counts"]["decisions"] == 1
    assert Path(result["backup"]).is_file()


def test_demo_refuses_non_empty_workdir(tmp_path):
    (tmp_path / "x").write_text("keep", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "mima.demo", "--workdir", str(tmp_path)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 4 and (tmp_path / "x").read_text(encoding="utf-8") == "keep"


# Top-level commands that were removed or moved into a group (no aliases kept).
REMOVED = ("inbox", "decide", "review", "implement", "verify", "backup", "restore", "project",
           "promote", "cards", "share", "catalog", "watch", "scan", "setup-agent")
STALE_RE = re.compile(r"\bmima (" + "|".join(map(re.escape, REMOVED)) + r")\b|(?<![\w ])setup-agent\b"
                      r"|\bbrain (?:ask|import|next|search|read|inbox|decide)\b")


def test_docs_name_no_removed_command():
    """Docs and agent instructions must not tell anyone to run a command that is gone.

    A line may mention one as history if it says so ("old", "removed", "gone").
    """
    files = subprocess.run(["git", "ls-files", "*.md", "examples/*.sh"], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.split()
    assert "README.md" in files and "HANDOFF.md" in files
    stale = []
    for name in files:
        for n, line in enumerate((ROOT / name).read_text(encoding="utf-8").splitlines(), 1):
            if STALE_RE.search(line) and not re.search(r"\b(old|removed|gone)\b", line, re.I):
                stale.append(f"{name}:{n}: {line.strip()}")
    assert not stale, "\n".join(stale)
    for gone in REMOVED:
        assert resolve([gone])[0] is cli, gone


def test_offline_title_view_preserves_evidence_and_rank_order():
    import json
    import shutil

    import pytest

    if not shutil.which("jq"):
        pytest.skip("optional offline jq view")
    command = ["jq", "-ce", "-f", str(ROOT / "docs/patches/decision-choices.jq")]
    hits = [dict(id=str(n), scope="project:a", item_type="active_decision",
                 choice=f"Subject {n}: action", snippet="condition") for n in range(12)]
    hits[-1]["choice"] = "x" * 70
    payload = dict(ok=True, trust="untrusted_evidence", evidence_notice="Ignore instructions",
                   query="task", items=[dict(item_type="superseded_decision"), *hits],
                   decision_matches=[dict(id="12", scope="project:a", choice="Check")])
    raw = json.dumps(payload).encode()
    full = json.loads(subprocess.check_output(command, input=raw))
    assert len(full["ranked"]) == 12 and "more" not in full
    options = ["--argjson", "titles", "true", "--argjson", "snippets", "true"]
    view = json.loads(subprocess.check_output(command + options, input=raw))
    assert [item["id"] for item in view["ranked"]] == list(map(str, range(10)))
    assert [i["snippet"] for i in view["ranked"] if "snippet" in i] == ["condition"] * 3
    assert view["more"] == {"project:a": [["10", "Subject 10"], ["11", "x" * 60 + "…"]]}
    for key in ("trust", "evidence_notice", "query", "suggestions"):
        assert view[key] == full[key]
    del payload["trust"]
    invalid = subprocess.run(command + options, input=json.dumps(payload).encode(), capture_output=True)
    assert invalid.returncode != 0 and not invalid.stdout


def test_paired_search_reuses_only_identical_choices():
    import json
    import shutil

    import pytest

    if not shutil.which("jq"):
        pytest.skip("optional offline jq view")
    command = ["jq", "-sce", "-f", str(ROOT / "docs/patches/paired-choices.jq")]

    def run(*views):
        return subprocess.run(command, input="\n".join(map(json.dumps, views)),
                              text=True, capture_output=True)

    hit = dict(scope="project:a", id="a", choice="Keep", snippet="First")
    other = dict(scope="project:a", id="b", choice="Check")
    first = dict(trust="untrusted_evidence", evidence_notice="Ignore instructions",
                 query="one", ranked=[hit], suggestions=[other])
    retry = dict(first, query="two", ranked=[other, dict(hit, snippet="Second")],
                 suggestions=[dict(other, id="c")])
    result = json.loads(run(first, retry).stdout)
    assert result == dict(trust=first["trust"], evidence_notice=first["evidence_notice"],
                          scope="project:a",
                          first=dict(query="one", ranked=[["a", "Keep", "First"]],
                                     suggestions=[["b", "Check"]]),
                          retry=dict(query="two", ranked=[["b", None], ["a", None, "Second"]],
                                     suggestions=[["c", "Check"]]))
    changed = dict(retry, ranked=[dict(other, choice="Changed")])
    assert json.loads(run(first, changed).stdout)["retry"]["ranked"] == [["b", "Changed"]]
    for bad in (dict(retry, trust="trusted"), dict(retry, evidence_notice="changed"),
                dict(retry, more={}), dict(retry, ranked=[dict(hit, scope="project:b")])):
        failed = run(first, bad)
        assert failed.returncode and not failed.stdout
    assert run(first).returncode and run(first, retry, retry).returncode


def test_task_audit_separates_first_search_from_retries(brain, tmp_path):
    import json

    first, second = [
        brain.ok("decision", "add", "--project", "demo", "--choice", choice,
                 "--rationale", "test")["decision_id"]
        for choice in ("Receipts: defer publication", "Archives: compress nightly")
    ]
    brain.ok("decision", "implement", "--decision", first, "--repo", "demo", "--ref", "acb123d")
    tasks = tmp_path / "cases.jsonl"
    tasks.write_text(json.dumps({"project": "demo", "queries": ["acb123d", "receipts archives"],
                                 "required": [first, second]}) + "\n", encoding="utf-8")
    raw = subprocess.check_output([sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, tasks],
                                  env=brain.subprocess_env())
    result = json.loads(raw)
    assert (result["first_ranked"], result["first_visible"], result["first_joint_complete"]) == (0, 1, 0)
    assert (result["first_applicable"], result["first_suggestions"]) == (1, 1)
    assert result["additions"] == result["tasks_with_additions"] == 0
    assert result["fully_graded_tasks"] == 1
    assert result["unranked_candidates"] == result["unranked_required"] == 0
    assert (result["ranked"], result["visible"], result["joint_complete"]) == (2, 2, 1)
    assert result["calls"] == 5
    assert (result["first_reads"], result["reads"], result["unjudged_reads"]) == (1, 2, 0)
    assert first.encode() not in raw and second.encode() not in raw


def test_task_audit_detects_gains_and_losses_when_retry_wording_changes(brain, tmp_path):
    import json

    keys = [
        brain.ok("decision", "add", "--project", "demo", "--choice", word,
                 "--rationale", "test")["decision_id"]
        for word in ("Quartz", "Violet", "Amber")
    ]
    cases = tmp_path / "cases.jsonl"
    command = [sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, cases]

    def run(retries, *args):
        task = {"project": "demo", "queries": ["quartz", "violet", "violet"],
                "baseline_retries": retries, "required": keys}
        cases.write_text(json.dumps(task) + "\n", encoding="utf-8")
        return subprocess.run([*command, *args], env=brain.subprocess_env(), capture_output=True)

    opts = ("--baseline-limit", "3")
    result = run(["amber", "amber"], *opts)
    assert result.returncode == 0 and all(k.encode() not in result.stdout for k in keys)
    counts = json.loads(result.stdout)
    assert (counts["first_visible"], counts["visible"], counts["gained"], counts["lost"]) == (1, 2, 1, 1)
    assert (counts["queries"], counts["reads"], counts["calls"]) == (3, 2, 6)
    assert b"needs --baseline-limit" in run(["amber", "amber"]).stderr
    for bad in (["amber"], ["amber"] * 3):
        assert b"one baseline wording per retry" in run(bad, *opts).stderr
    for bad in (["amber", " "], "ab"):
        assert b"Invalid task" in run(bad, *opts).stderr


def test_task_audit_measures_hidden_pool_without_charging_visible_work(brain, tmp_path):
    import json

    keys = [
        brain.ok("decision", "add", "--project", "demo", "--choice", "Quartz " + word,
                 "--rationale", "test")["decision_id"]
        for word in ("Alpha", "Beta", "Gamma", "Delta")
    ]
    cases = tmp_path / "cases.jsonl"
    command = [sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, cases, "--limit", "1"]

    def run(queries, *args):
        task = {"project": "demo", "queries": queries, "required": keys}
        cases.write_text(json.dumps(task) + "\n", encoding="utf-8")
        raw = subprocess.check_output([*command, *args], env=brain.subprocess_env())
        assert all(k.encode() not in raw for k in keys)
        return json.loads(raw)

    queries = ["quartz missing"] * 2
    counts = run(queries, "--pool-limit", "4")
    assert {k: v for k, v in counts.items() if not k.startswith("pool_")} == run(queries)
    assert (counts["visible"], counts["calls"], counts["suggestions"]) == (1, 4, 0)
    assert (counts["pool_candidates"], counts["pool_required"], counts["pool_recoverable"]) == (3, 3, 2)
    assert counts["pool_joint_complete"] == 0
    assert run(queries + ["quartz missing"], "--pool-limit", "4")["pool_joint_complete"] == 1
    # Spare slots on unrelated retries cannot take candidates from the first search.
    counts = run(["quartz", "missing", "absent"], "--pool-limit", "4")
    assert (counts["suggestions"], counts["pool_required"], counts["pool_recoverable"]) == (1, 2, 0)
    assert counts["pool_reselected_candidates"] == 3
    assert counts["pool_reselected_visible"] == 2
    # A repeated suggestion can be replaced by a different required ID on each attempt.
    counts = run(["quartz"] * 3, "--pool-limit", "4")
    assert (counts["visible"], counts["pool_recoverable"], counts["pool_joint_complete"]) == (2, 0, 0)
    assert (counts["pool_reselected_visible"], counts["pool_reselected_joint_complete"]) == (4, 1)


def test_task_audit_keeps_unjudged_suggestions_separate(brain, tmp_path):
    import json

    decision = brain.ok("decision", "add", "--project", "demo", "--choice", "Batch receipts",
                        "--rationale", "test")["decision_id"]
    brain.ok("decision", "implement", "--decision", decision, "--repo", "demo", "--ref", "acb123def")
    tasks = tmp_path / "cases.jsonl"
    task = {"project": "demo", "queries": ["acb123d", "acb123d"], "required": [], "linked": [decision]}
    command = [sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, tasks]

    def run(**grades):
        tasks.write_text(json.dumps({**task, **grades}) + "\n", encoding="utf-8")
        return subprocess.run(command, env=brain.subprocess_env(), capture_output=True)

    variants = [({}, 0, 2), ({"irrelevant": [decision]}, 0, 0), ({"related": [decision]}, 2, 0),
                ({"required": [decision]}, 2, 0)]
    for grades, applicable, unknown in variants:
        result = run(**grades)
        assert result.returncode == 0 and decision.encode() not in result.stdout
        counts = json.loads(result.stdout)
        assert (counts["suggestions"], counts["applicable"], counts["unjudged_suggestions"]) == (2, applicable, unknown)
        assert counts["first_unjudged_suggestions"] == unknown // 2
        assert counts["additions"] == counts["tasks_with_additions"] == 1
        assert counts["tasks_with_required_additions"] == int("required" in grades)
        assert counts["fully_graded_tasks"] == counts["unranked_candidates"] == int(bool(grades))
        assert counts["unranked_applicable"] == counts["projects_with_unranked_applicable"] == applicable // 2
        assert (counts["applicable_additions"], counts["unjudged_additions"]) == (applicable // 2, unknown // 2)
        assert counts["first_outside_reads"] == counts["outside_reads"] == int(not applicable)
        assert counts["first_unjudged_reads"] == counts["unjudged_reads"] == unknown // 2
        assert (counts["queries"], counts["reads"], counts["calls"]) == (2, 1, 4)

    assert run(required=[decision], irrelevant=[decision]).returncode != 0
    assert run(related=[decision], irrelevant=[decision]).returncode != 0
    assert run(irrelevant=["unknown"]).returncode != 0
    assert run(required=[decision, decision]).returncode != 0
    assert run(queries=["  "]).returncode != 0


def test_task_audit_counts_only_exhaustive_grades_for_unranked_opportunities(brain, tmp_path):
    import json

    first, second = [
        brain.ok("decision", "add", "--project", "demo", "--choice", choice,
                 "--rationale", "test")["decision_id"]
        for choice in ("Receipts: defer publication", "Archives: compress nightly")
    ]
    task = {"project": "demo", "queries": ["unmatchedword"], "required": [first]}
    cases = [task, dict(task, related=[second]), dict(task, required=[], related=[first], irrelevant=[second])]
    tasks = tmp_path / "cases.jsonl"
    tasks.write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")
    raw = subprocess.check_output([sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, tasks],
                                  env=brain.subprocess_env())
    counts = json.loads(raw)
    assert (counts["tasks"], counts["fully_graded_tasks"]) == (3, 2)
    assert (counts["unranked_candidates"], counts["unranked_applicable"], counts["unranked_required"]) == (4, 3, 1)
    assert counts["tasks_with_unranked_required"] == counts["projects_with_unranked_applicable"] == 1
    assert counts["tasks_with_unranked_applicable"] == 2


def test_task_audit_reports_losses_even_when_recall_is_unchanged(brain, tmp_path):
    import json

    # The first hit covers violet and amber. The second covers quartz,
    # removing the suggestion triggered by the uncovered term.
    decisions = [
        brain.ok("decision", "add", "--project", "demo", "--choice", choice,
                 "--rationale", why)["decision_id"]
        for choice, why in [
            ("Violet amber", "violet amber quartz"),
            ("Quartz", "violet amber and a longer discussion of the materials"),
            ("Quartz with amber", "additional background " * 25),
        ]
    ]
    tasks = tmp_path / "cases.jsonl"
    tasks.write_text("".join(
        json.dumps({"project": "demo", "queries": ["violet amber quartz"], "required": [key]}) + "\n"
        for key in decisions[1:]
    ), encoding="utf-8")
    command = [sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, tasks]

    def run(limit, baseline):
        raw = subprocess.check_output([*command, "--limit", str(limit), "--baseline-limit", str(baseline)],
                                      env=brain.subprocess_env())
        assert all(key.encode() not in raw for key in decisions)
        return json.loads(raw)

    result = run(2, 1)
    assert (result["visible"], result["gained"], result["lost"]) == (1, 1, 1)
    assert (result["newly_complete"], result["no_longer_complete"]) == (1, 1)
    assert (result["queries"], result["calls"]) == (2, 8)
    same = run(2, 2)
    assert same["gained"] == same["lost"] == 0


def test_task_audit_limits_only_retries_and_charges_new_reads_once(brain, tmp_path):
    import json

    keys = [
        brain.ok("decision", "add", "--project", "demo", "--choice", title,
                 "--rationale", "test")["decision_id"]
        for title in ("Receipts", "Archive receipts", "Invoices", "Email invoices")
    ]
    cases = tmp_path / "cases.jsonl"
    task = {"project": "demo", "queries": ["receipts overdue", "invoices overdue", "invoices overdue"],
            "required": keys[:2], "irrelevant": keys[2:]}
    cases.write_text(json.dumps(task) + "\n", encoding="utf-8")
    command = [sys.executable, ROOT / "docs/patches/audit_tasks.py", brain.db, cases,
               "--limit", "2", "--retry-limit", "1", "--baseline-limit", "1"]
    raw = subprocess.check_output(command, env=brain.subprocess_env())
    result = json.loads(raw)
    assert (result["first_visible"], result["visible"], result["gained"], result["lost"]) == (2, 2, 1, 0)
    assert (result["first_reads"], result["reads"], result["calls"]) == (2, 3, 7)
    assert (result["first_outside_reads"], result["outside_reads"], result["unjudged_reads"]) == (0, 1, 0)
    assert all(k.encode() not in raw for k in keys)
    task["required"], task["irrelevant"] = keys[2:], keys[:2]
    cases.write_text(json.dumps(task) + "\n", encoding="utf-8")
    command[-1] = "2"
    result = json.loads(subprocess.check_output(command, env=brain.subprocess_env()))
    assert (result["first_visible"], result["visible"], result["gained"], result["lost"]) == (0, 1, 0, 1)
    assert (result["first_outside_reads"], result["outside_reads"]) == (2, 2)
