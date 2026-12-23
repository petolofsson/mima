# Mima

**Local decision memory for developers and coding agents.**

Even the worlds smartest man will be lost in a badly organized library.

Imagine a library stripped of its catalog and shelf markers, where books are simply tucked wherever room can be found. Without an order to guide you back, a misplaced book isn't merely lost—it is gone for good.

Mima as a project, grew out of an earlier project, with this very dilemma, I had collected **529 research
documents**, roughly a total of million tokens. Our coding agent struggled to find
earlier work. Sometimes it found two reports that contradicted each other.

That raised a harder question. **Which advice did I actually follow, and why?**

An agent could read every page and still miss the answer because I never wrote it down.

Mima gives you and your coding agents a shared place to record those
decisions. Months later, a new agent can pick up the work, see which
decisions still apply and follow the evidence back to its source.

[Install Mima, connect your agent and try the demo in SETUP.md](SETUP.md)

## Record the decision and its limits

Imagine a bug report says that setting an import limit to zero skips every row.
An agent proposes a one-line fix that would use the default limit instead.

Here's what the team recorded in Mima.

| | Import limits |
| --- | --- |
| **Decision** | Use the project default when the limit is missing. An explicit zero imports no rows. |
| **Why** | Clients send zero to validate a file without writing any data. |
| **What we ruled out** | Treating zero as missing would turn a dry run into a real import. |

Now the agent knows what to check. Does the importer still validate the
file? Does it leave the database untouched? The answers determine whether
there's a bug to fix.

## How a project keeps its history

**Research → Decision → Implementation → Verification**

1. **Check earlier work.** Look up the current decision and any exceptions.
   If a question is still open, bring in research and review the evidence.
2. **Record the decision and its limits.** Write down what you chose, why
   and when it applies. Include alternatives worth remembering.
3. **Connect it to the code.** Link the commit or pull request that put
   the decision into practice.
4. **Record what you checked.** Keep the test result with the change so
   the next person can see what passed, what failed and what remains open.

When a decision changes, link the new one to the one it replaces. An agent
working on today's code can find the current rule. A maintainer investigating
an older release can follow the same trail backwards.

### What’s worth keeping?

**Would someone make a different choice if they knew this?**

A benchmark that ruled out a faster algorithm because it changed rounding
at the boundary is worth keeping. So is the exact input that exposed the
error. A future developer can use that case to evaluate a new approach.

## Where Mima helps

| Area | A question the next person might ask |
| --- | --- |
| Software architecture | Why do we still accept the old identifier after the migration? |
| AI-assisted development | Did another agent already try this fix? What went wrong? |
| Infrastructure and operations | Which outage led to this workaround? Can we remove it after the upgrade? |
| Security engineering | Who approved this exception, and which systems did it cover? |
| Research and performance | Which benchmark changed our choice of algorithm? |
| Open-source maintenance | Which clients depend on this surprising behavior? |

Mima keeps the library on your machine. You can use it across sessions
and switch coding agents without giving up the project's decision history.
Local lookup works offline without an API key.

## Acknowledgements

Mima takes its name from Harry Martinson’s *Aniara*.
[Graphiti](https://github.com/getzep/graphiti) inspired our ranking experiments,
[Mem0](https://github.com/mem0ai/mem0) prompted us to test a wider search,
and [Cognee](https://github.com/topoteretes/cognee) informed our checks for
project boundaries and source references.

Mima is open source under the [MIT License](https://github.com/petolofsson/mima/blob/v1.0.0/LICENSE).

## Benchmark

See [how Mima compares with Graphiti, Cognee, Mem0, Hindsight and Markdown search](BENCHMARK.md)
on finding the right decisions and getting a fix right on the first attempt.
