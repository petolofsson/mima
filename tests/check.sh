#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PY:?Set PY to the Python reference interpreter}"
mkdir -p target/tmp
export TMPDIR="$PWD/target/tmp" HF_HUB_OFFLINE=1
unset PYTHONOPTIMIZE MIMA_NO_EMBED
cargo fmt --all -- --check
cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings
cargo test --locked --offline --workspace
cargo test --locked --offline --workspace --all-features
cargo build --offline --locked --all-features --examples
cargo build --offline --locked --all-features
cargo build --offline --locked --release --all-features
for script in tests/{differential,recovery,interop,responses,probe,local}.py benchmarks/cli.py; do
    "$PY" "$script"
done
