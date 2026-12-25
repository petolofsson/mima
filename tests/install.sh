#!/usr/bin/env bash
# Run only against an isolated home, database and Git repository.
set -euo pipefail
bin=$(realpath "${1:?pass the installed mima path}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp" XDG_DATA_HOME="$tmp/data" MIMA_NO_EMBED=1
unset MIMA_DB MIMA_NO_LISTEN
git init -q "$tmp/shop"
cd "$tmp/shop"
test "$("$bin" --version)" = 'mima 2.0.2'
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
for tool in next search read ask import decision; do
  grep -q "\"mima_$tool\"" "$tmp/tools.json"
done
if grep -Eq '"mima_wait"|"copy"' "$tmp/tools.json"; then exit 1; fi

# Expose desktop helpers that flag any attempt to read or write the clipboard.
mkdir "$tmp/bin"
for tool in wl-copy wl-paste xclip xsel pbcopy pbpaste; do
  printf '%s\n' '#!/bin/sh' 'touch "$HOME/clipboard-used"' > "$tmp/bin/$tool"
  chmod +x "$tmp/bin/$tool"
done
export PATH="$tmp/bin:$PATH" DISPLAY=:99 WAYLAND_DISPLAY=wayland-test
if "$bin" wait --help || "$bin" listen --help || "$bin" ask --copy test || "$bin" import; then
  exit 1
fi
echo '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"mima_ask","arguments":{"prompt":"When should we retry?"}}}' |
  "$bin" mcp > "$tmp/ask.json"
grep -q '"isError":false' "$tmp/ask.json"
request=$(grep -oE 'req_[a-z0-9-]+' "$tmp/ask.json" | sed -n '1p')
test -n "$request"
echo 'Retry transient failures once.' > answer.md
"$bin" import answer.md --request "$request" --yes --json | grep -F '"status":"imported"'
"$bin" import - --request "$request" --yes --json < answer.md | grep -F '"duplicate":true'
test ! -e "$HOME/clipboard-used"
