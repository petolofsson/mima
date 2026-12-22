"""Step 0: the project comes from the git repo; `general` replaces `personal`."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import make_repo

from mima import projects
from mima.db import connect
from mima.errors import ConfirmationRequired, NotFound

PROMPT = "Which background job queue should this project use?"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = make_repo(tmp_path / "work" / "Alpha App", remote="git@example.com:me/alpha-app.git")
    monkeypatch.chdir(path)
    return path


def test_unlinked_repo_without_terminal_fails_and_changes_nothing(brain, repo):
    err = brain.fail(3, "ask", PROMPT)
    assert err["error"]["code"] == "repo_not_linked"
    assert "mima setup project link alpha-app" in err["error"]["message"]
    assert err["error"]["details"]["suggested_project"] == "alpha-app"
    for cmd in (["next"], ["search", "queue"]):
        assert brain.fail(3, *cmd)["error"]["code"] == "repo_not_linked"
    # Nothing was recorded, and --project still works without a link.
    assert brain.ok("next", "--scope", "general")["unreviewed"] == []
    assert brain.ok("ask", "--project", "beta", PROMPT)["scope"] == "project:beta"
    assert brain.ok("setup", "project")["project_slug"] is None


def test_linked_repo_routes_every_command(brain, repo):
    shown = brain.ok("setup", "project")
    assert shown["project_slug"] is None and shown["suggested_project"] == "alpha-app"
    linked = brain.ok("setup", "project", "link")
    assert linked["project_slug"] == "alpha-app" and linked["existing_project"] is False
    assert linked["remote_url"] == "git@example.com:me/alpha-app"
    assert brain.ok("setup", "project")["project_slug"] == "alpha-app"

    q = brain.ok("ask", PROMPT)
    assert q["scope"] == "project:alpha-app"
    n = brain.ok("next")
    assert n["next"]["action"] == "get_answer" and n["next"]["id"] == q["request_id"]
    rep = brain.ok("import", "-", "--yes", input="# Use Huey\n\nSmall and enough.\n")
    assert rep["project_slug"] == "alpha-app"
    assert [i["id"] for i in brain.ok("next")["unreviewed"]] == [rep["report_id"]]
    assert rep["report_id"] in [i["id"] for i in brain.ok("search", "Huey")["items"]]
    dec = brain.ok("decision", "add", "--choice", "Use Huey", "--rationale", "small", "--report", rep["report_id"])
    assert brain.ok("read", dec["decision_id"])["project_slug"] == "alpha-app"

    # An explicit --project wins over the repo; --scope general too.
    other = brain.ok("ask", "--project", "beta", PROMPT)
    assert other["scope"] == "project:beta"
    assert brain.ok("ask", "--scope", "general", PROMPT)["scope"] == "general"
    assert other["request_id"] not in [i["id"] for i in brain.ok("search", "background job queue")["items"]]

    # Relinking to an existing project reports both.
    again = brain.ok("setup", "project", "link", "beta")
    assert again["existing_project"] is True and again["previous_project"] == "alpha-app"
    assert brain.ok("setup", "project", "unlink")["removed_links"] >= 1
    brain.fail(3, "setup", "project", "unlink")
    brain.fail(3, "ask", PROMPT)


def test_moved_repo_is_found_by_its_remote(brain, tmp_path, monkeypatch, repo):
    brain.ok("setup", "project", "link", "alpha")
    clone = make_repo(tmp_path / "elsewhere" / "checkout", remote="git@example.com:me/alpha-app")
    monkeypatch.chdir(clone)
    assert brain.ok("ask", PROMPT)["scope"] == "project:alpha"
    assert brain.ok("setup", "project")["repo_root"] == str(clone.resolve())
    # A repo without a remote, in a new place, is not matched.
    monkeypatch.chdir(make_repo(tmp_path / "plain"))
    brain.fail(3, "ask", PROMPT)


def test_subfolder_of_repo_uses_the_repo(brain, repo, monkeypatch):
    brain.ok("setup", "project", "link")
    sub = repo / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert brain.ok("ask", PROMPT)["scope"] == "project:alpha-app"


def test_outside_a_repo_research_goes_to_general(brain):
    assert brain.ok("setup", "project") == {"ok": True, "repo_root": None, "remote_url": None,
                                   "project_slug": None, "scope": "general"}
    q = brain.ok("ask", PROMPT)
    assert q["scope"] == "general"
    brain.fail(2, "setup", "project", "link")  # nothing to link outside a repo
    rep = brain.ok("import", "--request", q["request_id"], "-", "--yes", input="# Answer\n\nIt depends.\n")
    # Read views outside a repo show every scope.
    brain.ask("alpha", PROMPT)
    assert [i["id"] for i in brain.ok("next")["unreviewed"]] == [rep["report_id"]]
    assert brain.ok("next", "--scope", "general")["unreviewed"][0]["scope"] == "general"
    hits = brain.ok("search", "background job queue")["items"]
    assert {i["scope"] for i in hits} == {"general", "project:alpha"}
    assert {i["scope"] for i in brain.ok("search", "background job queue", "--scope", "general")["items"]} == {"general"}
    # The old name `personal` is no longer accepted.
    brain.fail(2, "search", "queue", "--scope", "personal")
    brain.fail(2, "ask", "--scope", "personal", "x?")
    assert brain.ok("next", "--scope", "general")["scope"] == "general"
    brain.fail(2, "decision", "add", "--choice", "x", "--rationale", "y")


def test_terminal_prompt_links_or_aborts(brain, repo):
    conn = connect(brain.db)
    asked = []

    def no(q):
        asked.append(q)
        return False

    with pytest.raises(ConfirmationRequired):
        projects.repo_project(conn, ask=no)
    assert "Start one called `alpha-app`?" in asked[0]
    assert conn.execute("SELECT COUNT(*) FROM repo_links").fetchone()[0] == 0

    brain.ask("alpha-app", PROMPT)  # the project now exists, unlinked
    assert projects.repo_project(conn, ask=lambda q: asked.append(q) or True) == "alpha-app"
    assert "Use the existing project `alpha-app`?" in asked[1]
    assert projects.repo_project(conn, ask=None) == "alpha-app"


def test_unlinked_error_has_no_prompt_with_ask_none(brain, repo):
    conn = connect(brain.db)
    with pytest.raises(NotFound):
        projects.repo_project(conn, ask=None)


def test_version_1_library_is_upgraded(brain, repo):
    brain.ask("alpha", PROMPT)
    raw = sqlite3.connect(brain.db)
    raw.execute("DROP TABLE repo_links")
    raw.execute("PRAGMA user_version = 1")
    raw.commit()
    raw.close()
    assert brain.ok("setup", "project", "link", "alpha")["existing_project"] is True
    raw = sqlite3.connect(brain.db)
    from mima import SCHEMA_VERSION

    assert raw.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    raw.close()
    assert brain.ok("next")["unreviewed"] == []


def test_slug_from_folder_name():
    assert projects.slug_from_name("Alpha App") == "alpha-app"
    assert projects.slug_from_name("my_repo.v2") == "my_repo-v2"
    assert projects.slug_from_name("...") == "project"
    assert projects.normalise_remote("https://example.com/me/x.git/") == "https://example.com/me/x"


def test_repo_is_found_without_the_git_program(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "work" / "beta", remote="https://example.com/me/beta.git")
    (repo / "src" / "deep").mkdir(parents=True)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # no git anywhere
    found = projects.detect_repo(repo / "src" / "deep")
    assert found == projects.Repo(root=str(repo.resolve()), remote="https://example.com/me/beta")


def test_worktree_git_file_and_its_common_config(tmp_path):
    main = make_repo(tmp_path / "main", remote="git@example.com:me/gamma.git")
    wt_meta = main / ".git" / "worktrees" / "feature"
    wt_meta.mkdir(parents=True)
    (wt_meta / "commondir").write_text("../..\n")
    wt = tmp_path / "feature"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_meta}\n")
    found = projects.detect_repo(wt)
    assert found.root == str(wt.resolve()) and found.remote == "git@example.com:me/gamma"


def test_ceiling_folder_stops_the_search(tmp_path, monkeypatch):
    make_repo(tmp_path / "outer")
    inner = tmp_path / "outer" / "inner"
    inner.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(inner))
    assert projects.detect_repo(inner) is None
