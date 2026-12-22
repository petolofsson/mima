# Sample data

Fixtures used by the test suite (`tests/`) and the demo (`python -m mima.demo`).
`{{REQUEST_ID}}` / `{{OTHER_REQUEST_ID}}` are placeholders the tests and demo replace with real
request ids from `mima ask`, so the files look like browser-AI answers.

| File | What it simulates |
| --- | --- |
| `provider-a-report.md` | Provider A's export for a request (marker on its own line at the top). |
| `provider-b-report.md` | Provider B's export for the same request (bold marker decoration). |
| `echoed-prompt-report.md` | An export that echoes the prompt, so the same marker appears twice. |
| `conflicting-markers.md` | Two different request markers: import is refused. |
| `missing-marker-export.md` | An export where the provider dropped the marker: recover with `mima import --request`. |
| `review-digest.json` | `mima decision review --input` payload. |
