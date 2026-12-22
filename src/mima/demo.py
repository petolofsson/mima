"""End-to-end demo: ``python -m mima.demo [--workdir DIR] [--keep]``.

Runs the real ``mima`` CLI (as ``python -m mima``) against a throwaway library: its own database
and simulated browser answers inside a temporary directory. It never reads or writes your real
library, and it makes no network calls.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# The sample answers live in the source checkout's examples/ (not in the installed package).
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
FIXTURES = EXAMPLES / "fixtures"
PROMPTS = EXAMPLES / "prompts"


class DemoError(RuntimeError):
    pass


class Demo:
    def __init__(self, root: Path):
        self.root = root
        self.answers = root / "answers"
        self.data = root / "data"
        self.out = root / "out"
        for d in (self.answers, self.data, self.out):
            d.mkdir(parents=True, exist_ok=True)
        self.db = self.data / "brain.db"
        self.env = {
            **os.environ,
            "MIMA_DB": str(self.db),
            "MIMA_ACTOR": "",
            "MIMA_NO_EMBED": "1",
            "MIMA_NO_LISTEN": "1",
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_DATA_HOME": str(root / "xdg-data"),
        }

    def brain(self, *args: str, stdin: str | None = None, expect: int = 0) -> dict:
        shown = "mima --json " + " ".join(shlex.quote(a) for a in args)
        print(f"\n$ {shown}" + ("  <<< (json on stdin)" if stdin is not None else ""))
        proc = subprocess.run([sys.executable, "-m", "mima", "--json", *args], input=stdin,
                              capture_output=True, text=True, env=self.env, timeout=120)
        if proc.returncode != expect:
            raise DemoError(f"{shown} exited {proc.returncode} (expected {expect})\n{proc.stdout}{proc.stderr}")
        return json.loads(proc.stdout)

    def fixture(self, name: str, **ids: str) -> str:
        text = (FIXTURES / name).read_text(encoding="utf-8")
        for key, value in ids.items():
            text = text.replace("{{" + key + "}}", value)
        return text


def say(text: str) -> None:
    print(f"  -> {text}")


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def run(root: Path) -> dict:
    d = Demo(root)
    print(f"Demo library: {root}  (temporary; your real library is not touched)")

    step("1. Ask: register a research request and get a paste-ready prompt")
    q = d.brain("ask", "--project", "alpha", "--prompt-file", str(PROMPTS / "alpha-queue.md"))
    req = q["request_id"]
    say(f"request {req}")
    say("prompt footer: " + q["paste_ready_prompt"].strip().splitlines()[-1])

    step("2. Two browser AIs answer; each answer is imported against the request")
    reports = {}
    for name in ("provider-a", "provider-b"):
        answer = d.answers / f"{name}.md"
        answer.write_text(d.fixture(f"{name}-report.md", REQUEST_ID=req), encoding="utf-8")
        reports[name] = d.brain("import", "--request", req, str(answer), "--yes")["report_id"]
        say(f"{name}.md -> {reports[name]}")
    again = d.brain("import", "--request", req, str(d.answers / "provider-a.md"), "--yes")
    say(f"importing provider-a.md again: {again['status']}, nothing added")

    step("3. A fresh agent session: next, read, review")
    waiting = d.brain("next", "--project", "alpha")
    say(f"{len(waiting['unreviewed'])} unreviewed report(s) for alpha")
    rep_a = reports["provider-a"]
    read = d.brain("read", rep_a)
    say(f"read {rep_a}: {len(read['content'])} chars, trust={read['trust']}")
    d.brain("decision", "review", rep_a, "--actor", "claude", "--input", "-",
            stdin=(FIXTURES / "review-digest.json").read_text(encoding="utf-8"))
    say(f"{len(d.brain('next', '--project', 'alpha')['unreviewed'])} report(s) still unreviewed")

    step("4. Decide, implement, verify")
    dec = d.brain("decision", "add", "--project", "alpha", "--actor", "claude", "--input", "-", stdin=json.dumps({
        "choice": "Use Huey with SQLite storage for alpha's job queue",
        "rationale": "Single-node service; no broker to operate.",
        "reports": [rep_a],
    }))["decision_id"]
    imp = d.brain("decision", "implement", "--decision", dec, "--repo", "alpha-api", "--ref", "abc1234",
                  "--actor", "claude")["implementation_id"]
    d.brain("decision", "verify", "--implementation", imp, "--status", "pass", "--notes", "staging soak ok",
            "--actor", "claude")
    say(f"decision {dec} -> implementation {imp} -> verified pass")

    step("5. Search: memory survives across sessions")
    hits = d.brain("search", "background job queue", "--project", "alpha")["items"]
    for h in hits[:3]:
        say(f"{h['item_type']}: {h['title_or_question']}")

    step("6. Backup, simulated corruption, restore")
    backup = d.out / "backups" / "brain-backup.db"
    backup.parent.mkdir()
    bk = d.brain("library", "backup", str(backup))
    say(f"backup integrity={bk['integrity']} counts={bk['counts']}")
    for suffix in ("-wal", "-shm"):
        p = d.db.with_name(d.db.name + suffix)
        if p.exists():
            p.unlink()
    d.db.write_bytes(b"not a database" * 64)
    say("live database overwritten with junk")
    rs = d.brain("library", "restore", str(backup), "--yes")
    say(f"restore integrity={rs['integrity']}; damaged file kept at {rs['previous_db_saved_as']}")
    if rs["counts"] != bk["counts"]:
        raise DemoError("restored counts differ from the backup")
    after = d.brain("search", "background job queue", "--project", "alpha")["items"]
    say(f"search after restore: {len(after)} hit(s), top: {after[0]['title_or_question']}")
    if [h["id"] for h in after] != [h["id"] for h in hits]:
        raise DemoError("search results changed after restore")

    print("\nDemo complete: every step passed.")
    return {"request": req, "reports": reports, "decision": dec, "implementation": imp,
            "backup": str(backup), "counts": bk["counts"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mima.demo", description=__doc__.splitlines()[0])
    ap.add_argument("--workdir", type=Path, help="run in this new or empty directory instead of a temp dir")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory afterwards")
    ap.add_argument("--examples", type=Path, help="the checkout's examples/ folder (default: next to this source)")
    args = ap.parse_args(argv)
    global FIXTURES, PROMPTS
    examples = (args.examples or EXAMPLES).resolve()
    FIXTURES, PROMPTS = examples / "fixtures", examples / "prompts"
    if not (FIXTURES / "review-digest.json").is_file():
        print(f"error: no sample answers in {examples}. The demo runs from a source checkout; "
              "pass --examples <checkout>/examples", file=sys.stderr)
        return 2
    if args.workdir:
        root = args.workdir.resolve()
        if root.exists() and any(root.iterdir()):
            print(f"error: --workdir {root} is not empty", file=sys.stderr)
            return 4
        root.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        root = Path(tempfile.mkdtemp(prefix="mima-demo-"))
        cleanup = not args.keep
    try:
        run(root)
    except DemoError as exc:
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        if cleanup:
            shutil.rmtree(root, ignore_errors=True)
        else:
            print(f"Files kept in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
