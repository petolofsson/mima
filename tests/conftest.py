"""Shared fixtures: an isolated Mima environment (db and a folder for answer files) per test."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import CliRunner

from mima import db
from mima.cli import cli

FIXTURES = Path(__file__).resolve().parent.parent / "examples" / "fixtures"


@dataclass
class Run:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def json(self):
        return json.loads(self.stdout)


class BrainEnv:
    """A private Mima installation rooted in a temporary directory."""

    def __init__(self, root: Path, name: str = "owner"):
        self.root = root / name
        self.answers = self.root / "answers"
        self.data_dir = self.root / "data"
        for d in (self.answers, self.data_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db = self.data_dir / "brain.db"

    @property
    def env(self) -> dict[str, str]:
        return {
            "MIMA_DB": str(self.db),
            "MIMA_ACTOR": "",
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "XDG_DATA_HOME": str(self.root / "xdg-data"),
            "MIMA_NO_LISTEN": "1",  # never start a real clipboard listener from a test
        }

    def run(self, *args: str, input: str | bytes | None = None) -> Run:
        runner = CliRunner()
        result = runner.invoke(cli, list(args), input=input, env=self.env, catch_exceptions=False,
                               prog_name="mima")
        return Run(result.exit_code, result.stdout, result.stderr)

    def ok(self, *args: str, input: str | bytes | None = None):
        """Run with --json, assert exit 0 and return the parsed object."""
        r = self.run("--json", *args, input=input)
        assert r.exit_code == 0, f"mima {' '.join(args)} -> {r.exit_code}\n{r.stdout}\n{r.stderr}"
        data = r.json
        assert data["ok"] is True
        return data

    def fail(self, code: int, *args: str, input: str | bytes | None = None):
        r = self.run("--json", *args, input=input)
        assert r.exit_code == code, f"expected exit {code}, got {r.exit_code}\n{r.stdout}\n{r.stderr}"
        data = r.json
        assert data["ok"] is False and data["exit_code"] == code
        return data

    # -- helpers ------------------------------------------------------------------------------

    def ask(self, project: str | None, prompt: str) -> dict:
        args = ["ask", prompt]
        args += ["--project", project] if project else ["--scope", "general"]
        return self.ok(*args)

    def import_file(self, name: str, content: str | bytes, *args: str) -> dict:
        """Save an answer as a file and import it (its Mima-Request line picks the request)."""
        path = self.answers / name
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return self.ok("import", str(path), "--yes", *args)

    def report_text(self, marker_line: str | None, body: str) -> str:
        head = f"{marker_line}\n\n" if marker_line else ""
        return f"{head}{body}\n"

    def subprocess_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("MIMA_")}
        env.update(self.env)
        env.pop("MIMA_ACTOR")
        env["PYTHONUNBUFFERED"] = "1"
        return env


@pytest.fixture(autouse=True)
def outside_any_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run every test from a folder outside any git repo, so the real checkout is never detected."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(db, "_local_installed", lambda: False)  # No model downloads in tests.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for var in tuple(os.environ):
        if var.startswith("MIMA_") or var in ("GIT_DIR", "GIT_WORK_TREE", "OPENAI_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("MIMA_NO_LISTEN", "1")
    return cwd


def make_repo(path: Path, remote: str | None = None) -> Path:
    """A fresh git repo at `path` (with an `origin` remote if given)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


@pytest.fixture
def brain(tmp_path: Path) -> BrainEnv:
    return BrainEnv(tmp_path)
