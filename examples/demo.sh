#!/usr/bin/env sh
# End-to-end Mima demo in a throwaway library (own temp DB, config and Downloads folder).
# Never touches your real library or ~/Downloads. Extra arguments go to the demo, e.g. --keep.
set -eu
cd "$(dirname "$0")/.."
if command -v uv >/dev/null 2>&1; then
    exec uv run python -m mima.demo "$@"
else
    exec python3 -m mima.demo "$@"
fi
