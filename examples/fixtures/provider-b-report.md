**Mima-Request:** {{REQUEST_ID}}

# Queue choice: second opinion

## Recommendation

Agree with a SQLite-backed queue for now. Keep the job interface narrow so switching to a
broker later is a small change.

## Risks

- Long-running jobs block a worker; set timeouts.
- Back up the queue database together with application data.
