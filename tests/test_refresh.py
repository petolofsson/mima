"""`mima refresh`: bring the routine up to date in every linked repo, in one command."""

from __future__ import annotations

import shutil

from conftest import make_repo

from mima import agent


def linked_repo(brain, monkeypatch, path, *setup_args):
    make_repo(path)
    monkeypatch.chdir(path)
    brain.ok("setup", "project", "link", path.name.lower())
    if setup_args:
        brain.ok(*setup_args)
    return path


def make_stale(file):
    text = file.read_text()
    file.write_text(text.replace("## Mima research memory", "## Mima research memory (old)"))


def test_refresh_updates_every_linked_repo_and_keeps_the_agent(brain, tmp_path, monkeypatch):
    a = linked_repo(brain, monkeypatch, tmp_path / "Alpha", "setup", "agent")
    b = linked_repo(brain, monkeypatch, tmp_path / "Beta", "--actor", "codex", "setup", "agent")
    (b / "AGENTS.md").write_text("# My notes\n\n" + (b / "AGENTS.md").read_text() + "\nMore notes.\n")
    for repo in (a, b):
        make_stale(repo / "AGENTS.md")
    monkeypatch.chdir(tmp_path)  # works from anywhere

    out = brain.ok("refresh")
    assert out["updated"] == 2
    assert (a / "AGENTS.md").read_text() == agent.render_block("claude")
    text_b = (b / "AGENTS.md").read_text()
    assert agent.render_block("codex") in text_b
    assert text_b.startswith("# My notes\n") and text_b.endswith("More notes.\n")

    again = brain.ok("refresh")
    assert again["updated"] == 0
    assert {f["status"] for r in again["repos"] for f in r["files"]} == {"unchanged"}


def test_refresh_leaves_files_without_a_routine_and_lists_missing_repos(brain, tmp_path, monkeypatch):
    plain = linked_repo(brain, monkeypatch, tmp_path / "Plain", "next")
    (plain / "CLAUDE.md").write_text("@AGENTS.md\n")
    gone = linked_repo(brain, monkeypatch, tmp_path / "Gone", "setup", "agent")
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(gone)

    out = brain.ok("refresh")
    by_root = {r["repo_root"]: r for r in out["repos"]}
    assert by_root[str(plain)]["files"] == []
    assert (plain / "CLAUDE.md").read_text() == "@AGENTS.md\n"
    assert not (plain / "AGENTS.md").exists()
    assert by_root[str(gone)]["missing"] is True
    assert out["updated"] == 0


def test_refresh_updates_a_routine_kept_in_claude_md(brain, tmp_path, monkeypatch):
    repo = linked_repo(brain, monkeypatch, tmp_path / "Gamma", "setup", "agent", "--file", "CLAUDE.md")
    make_stale(repo / "CLAUDE.md")
    out = brain.ok("refresh")
    assert [f["status"] for f in out["repos"][0]["files"]] == ["updated"]
    assert (repo / "CLAUDE.md").read_text() == agent.render_block("claude")
