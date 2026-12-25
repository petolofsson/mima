#!/usr/bin/env bash
# Run only against an isolated home, database and Git repository.
set -euo pipefail
bin=$(realpath "${1:?pass the installed mima path}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp" XDG_DATA_HOME="$tmp/data" MIMA_NO_LISTEN=1 MIMA_NO_EMBED=1
unset MIMA_DB
git init -q "$tmp/shop"
cd "$tmp/shop"
test "$("$bin" --version)" = 'mima 2.0.1'
"$bin" init
"$bin" setup project link shop
echo '{"choice":"Checkout: reuse the payment key","rationale":"Prevent duplicate orders"}' |
  "$bin" decision add --input -
if "$bin" init; then exit 1; fi
"$bin" search payment --choices --json | grep -F 'reuse the payment key'
"$bin" library backup "$tmp/copy.db"
"$bin" --db "$tmp/copy.db" check --json | grep -F '"ok":true'
"$bin" library restore "$tmp/copy.db" --yes
"$bin" next --compact --json | grep -F 'project:shop'
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' |
  "$bin" mcp > "$tmp/tools.json"
for tool in next search read ask import wait decision; do
  grep -q "\"mima_$tool\"" "$tmp/tools.json"
done
