#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${BASE:?Set BASE to the absolute path of the Python reference pytest interpreter}"
export TMPDIR="$PWD/target/tmp" PYTHONPATH="$PWD/tests/acceptance:$PWD/target/reference/src"
export HF_HUB_OFFLINE=1
cargo build --offline --locked --all-features --examples
cd target/reference
"$BASE" -B -m pytest -p replay -q tests/test_{source_matches,decision_matches,search_golden,compact,replacements}.py
