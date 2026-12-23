"""Exercise a native Mima installation in a private, disposable home."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

binary = Path(sys.argv[1]).resolve(strict=True)
mode = sys.argv[2]
assert mode in ("keyword", "clipboard", "local")
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp).resolve()
    repo = home / "Shop example"
    subprocess.run(["git", "init", "-q", repo], check=True)
    env = dict(PATH="/usr/bin:/bin", HOME=str(home), MIMA_NO_LISTEN="1")
    if sys.platform == "darwin":
        db = home / "Library/Application Support/mima/mima.db"
    else:
        db = home / "scratch.db"
        env["MIMA_DB"] = str(db)
    if mode == "local":
        for key in ("MIMA_RS_MODEL", "ORT_DYLIB_PATH"):
            env[key] = os.environ[key]
        if sys.platform == "darwin" and os.uname().machine == "x86_64":
            # Resolve Homebrew libraries only for the test executable.
            env["DYLD_LIBRARY_PATH"] = str(Path(env["ORT_DYLIB_PATH"]).parent)

    def run(*args, request=None):
        proc = subprocess.run(
            [binary, *args], input=request, cwd=repo, env=env, text=True,
            stdout=subprocess.PIPE, timeout=30
        )
        assert proc.returncode == 0, proc.stdout
        return json.loads(proc.stdout)

    def cli(*args):
        return run("--json", *args)

    def mcp(tool, **params):
        call = dict(name=tool, arguments=dict(cwd=str(repo), **params))
        request = dict(jsonrpc="2.0", id=1, method="tools/call", params=call)
        reply = run("mcp", request=json.dumps(request) + "\n")["result"]
        assert not reply["isError"], reply
        return json.loads(reply["content"][0]["text"])

    cli("init")
    assert db.is_file()
    cli("setup", "project", "link", "shop")
    if mode == "clipboard":
        # Never overwrite a developer's clipboard.
        assert os.environ.get("GITHUB_ACTIONS") == "true" and sys.platform == "darwin"
        prompt = cli("ask", "How do we handle refunds?", "--copy")
        assert prompt["copy_tool"] == "pbcopy"
        assert subprocess.check_output(["/usr/bin/pbpaste"], text=True) == prompt["paste_ready_prompt"]
        key = prompt["request_id"]
        answer = f"Mima-Request-Start: {key}\nUse a refund key.\nMima-Request-End: {key}"
        subprocess.run(["/usr/bin/pbcopy"], input=answer, text=True, check=True)
        assert cli("wait", key, "--timeout", "8")["status"] == "imported"
    else:
        decision = cli("decision", "add", "--choice", "Checkout: reuse the payment key",
                       "--rationale", "Prevent duplicate charges")
        if mode == "local":
            cli("library", "reindex", "--all", "--provider", "local")
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
                row = conn.execute("SELECT embed_model, length(vec) FROM graph_nodes").fetchone()
                assert row == ("BAAI/bge-small-en-v1.5", 384 * 4), row
        status = mcp("mima_next", compact=True)
        assert status["scope"] == "project:shop"
        if mode == "local":
            assert status["embedding_provider"] == "local"
        for result in (cli("search", "payment", "--choices"),
                       mcp("mima_search", query="payment", choices=True)):
            assert not result.get("warnings"), result
            assert result["items"][0]["id"] == decision["decision_id"]
    assert cli("check")["ok"]
    print(mode, "passed")
