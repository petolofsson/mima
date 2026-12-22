> You asked:
>
> Which background job queue should project alpha use?
>
> Mima-Request: {{REQUEST_ID}}

# Answer

Use a SQLite-backed queue until you need more than one worker host.

Mima-Request: {{REQUEST_ID}}
