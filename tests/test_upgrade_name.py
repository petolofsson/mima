"""Fresh and previous installations use one database and strict marker matching."""

import os
import subprocess
import sys


def test_previous_installation(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"))
    script = """
from mima import agent, config, markers
from mima.errors import SafetyRefusal
import sys

name = sys.argv[1]
assert config.default_db_path().parts[-2:] == (name, name + ".db")
a, b = "req_k7m3q9xd", "req_k7m3q9xf"
old = f"Previous-Request-Start: {a}"
new = f"Mima-Request-End: {b}"
assert markers.find_marker(new).request_id == b
assert markers.find_marker("Other-Request: " + a).status == "none"
if name == "mima":
    assert markers.find_marker(old).status == "none"
else:
    assert markers.find_marker(old).request_id == a
    assert markers.find_marker(old + "\\n" + new).status == "conflict"
    assert markers.find_marker(f"---\\nprevious_request: {a}\\n---\\n" + new).status == "conflict"
    assert markers.answer_meta("Previous-Summary: Good")["summary"] == "Good"
    block = agent.render_block()
    old_block = block.replace("mima:", "previous:")
    assert agent.apply_block("notes\\n" + old_block, block) == "notes\\n" + block
    for bad in (old_block + block, old_block.replace("previous:end", "mima:end")):
        try:
            agent.apply_block(bad, block)
        except SafetyRefusal:
            continue
        raise AssertionError("ambiguous managed instruction markers")
"""
    for name in ("mima", "previous"):
        if name == "previous":
            config = tmp_path / ".config/mima/previous-name"
            config.parent.mkdir(parents=True)
            config.write_text(name + "\n")
        subprocess.run([sys.executable, "-c", script, name], env=env, check=True)
