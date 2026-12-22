# Live browser checklist

This checklist covers the manual clipboard handoff. Browser automation
belongs to a separate project. The automated Mima suite uses fixture
files and cannot confirm live browser behavior. Keep every result cell
`pending` until someone observes that step in a live run.

## How to run one row

1. `mima ask --project alpha --prompt-file examples/prompts/alpha-queue.md` (copies the prompt to
   the clipboard), then paste the prompt into the provider's chat.
2. Click the provider's Copy button on the reply. When `ask` said `listening: true`, Mima imports
   it by itself within a second or two; otherwise run `mima import` (it reads the clipboard).
3. Record:
   - **Marker Survived**: the copied answer still contains the `Mima-Request-Start: req_…` and
     `Mima-Request-End: req_…` lines.
   - **Download Detected**: from the removed download-folder route; `n/a` for copied answers.
   - **Request Matched**: `mima next --project alpha` lists it under the right request.
   - **Fresh-Session Retrieved**: a new agent session with no chat history finds it with
     `mima next` / `mima search`.
   - **Manual Fallback Needed**: whether `--request` or `--latest` was needed because the marker was lost.
4. Set **Status** to `pass` or `fail` only after doing all of the above.

| Browser & Mode | Marker Survived | Download Detected | Request Matched | Fresh-Session Retrieved | Manual Fallback Needed | Status |
|---|---|---|---|---|---|---|
| Firefox — Claude web (copy reply, 2026-12-05) | no (lost at copy step) | no (file had no marker) | yes (after manual import) | yes (fresh `claude -p` session via `mima next`, 2026-12-05) | yes | fail |
| Firefox — Claude web (copy reply, retest 2026-12-05) | yes (top and bottom) | no (copied, not downloaded) | yes (`--latest`, marker matched) | yes (fresh `claude -p` session via `mima next`, 2026-12-05) | yes | fail |
| Firefox — Claude web (copied, auto-imported by the listener) | pending | pending | pending | pending | pending | pending |
| Firefox — Provider A | pending | pending | pending | pending | pending | pending |
| Firefox — Provider B | pending | pending | pending | pending | pending | pending |
