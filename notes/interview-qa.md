# Interview Q&A — itinerary-cc

Questions this project invites, and answers worth giving. Written to be *spoken*,
not read out. Where an answer has a weakness, the weakness is in the answer —
conceding the cost first is what makes the rest of it credible.

The one thing to have ready, because it is the whole project in a sentence:

> **Gen 2 deletes your agent code. It does not delete your product code.**

---

## 0. The 90-second version

Four beats. Problem, shape, hard part, number.

> I'd built a trip planner on LangGraph — I owned the planner loop, the tool
> dispatch, the critic, the retries. Then I rebuilt the same product with Claude
> Code running as a subprocess, to find out what's actually mine and what I was
> only writing because no one had productised the loop yet.
>
> The integration is about 280 lines. It launches the process, reads its
> newline-delimited JSON on stdout, and translates its event vocabulary into
> mine. That's it — no loop, no dispatch, no retry logic.
>
> The hard part wasn't the integration, it was that **an agent you don't control
> still has to be governed.** So the repo supplies four things the subprocess
> doesn't come with: domain rules, an event log in Postgres, a critic with its
> own context, and hooks that enforce the rules the prompt only asks for.
>
> Same prompt, before and after I fixed what the traces showed me: 31 turns,
> 329 seconds, 54 cents, and it died on a turn limit. After: 13 turns, 154
> seconds, 20 cents. With a memory server, 103 seconds.

Then stop. Let them pick the thread.

---

## 1. Architecture

### "Walk me through the architecture."

Four processes and one table that connects them.

```
browser ──SSE── server.py ──┐
                             ├── Postgres (runs, events)
  CLI ── main.py ────────────┘        ▲
            │                         │
            └── runner.py ── subprocess: claude -p --output-format stream-json
                                 │         ▲
                                 │         └── .claude/ (CLAUDE.md, agents, hooks)
                                 └── MCP servers (trip-memory, memory)
```

`runner.py` has exactly three jobs: build the command line, read the stream,
normalise the vocabulary. Everything downstream — the terminal renderer, the
Postgres writer, the web UI — consumes plain dicts and has no idea Claude Code
exists. That indirection cost me about fifteen lines and it's why checkpoint 3's
web UI needed no changes to checkpoint 2's code.

### "What does your code actually own, then?"

The four things the subprocess can't bring with it:

| Layer | Mine | Why it can't be theirs |
|---|---|---|
| domain | `.claude/CLAUDE.md` | what a good trip plan *is* |
| memory | Postgres `runs` + `events` | their session store isn't my product's DB |
| judgement | `trip-critic` subagent | my quality bar, not a general one |
| enforcement | `hooks/guard.py` | my invariants |

That table is the answer to "isn't this just shelling out to a CLI?" The CLI
supplies the loop. None of those four come free.

### "Why a subprocess and not the SDK?"

Honest answer: for this, nothing — the SDK would be cleaner, and in production
I'd use it. I used the subprocess deliberately because the process boundary is
the thing I wanted to understand. stdout is a contract you can read with your
eyes. Once you've seen `--output-format stream-json`, the SDK stops being
magic — it's a parser over the same bytes.

---

## 2. The thesis

### "So Gen 2 means you write less code?"

Less *agent* code. The loop, the dispatch, the retry ladder, the critic wiring —
gone, maybe 600 lines of LangGraph down to 90. The database, the event schema,
the SSE endpoint, the UI, the domain rules, the validator: all still mine, all
still the same size.

Which is the useful lesson, because the agent loop was never the valuable part.
It was the part that *felt* valuable because it was hard to write.

### "Where does Gen 2 cost you?"

Three places, measured:

1. **Observability inverts.** In Gen 1 I had a stack trace. Now I have an event
   stream from someone else's process, and anything I didn't capture is gone.
   That's why Postgres arrived at checkpoint 2 and not checkpoint 5.
2. **Control is indirect.** I can't `if` my way out of a problem. I set up
   context, capabilities and enforcement, then let it run. Debugging means
   reading a trace, not stepping a debugger.
3. **MCP is more work than a function call** for my own tools. A function plus a
   schema entry becomes a server, a config file, and permitted tool names.

The third one is worth volunteering unprompted — it shows you evaluated the thing
instead of adopting it.

---

## 3. Streaming and Postgres

### "Why Postgres? You already had a live stream."

Because reading a pipe consumes it. A UI built on a live-only stream is broken by
design: refresh the page and the run is gone, and a second viewer gets nothing.

So: **write the event durably, then forward it.** Clients replay from their
last-seen sequence number, then tail. The DB is the source of truth and the
stream is a convenience.

It paid for itself three times, which is the part worth saying out loud. I
changed my mind about the event shape three separate times — adding a subagent
parent id, fixing a run's summary row, aggregating multi-segment results — and
every time I backfilled from stored events instead of re-running agents at 20
cents a go. **Storing the raw payload meant questions that arrived after the
schema were still answerable.**

### "How does the live tail work?"

Postgres `LISTEN`/`NOTIFY` as a doorbell. A trigger fires `pg_notify` with just
the run id; the listener wakes and does `SELECT ... WHERE seq > last_seen`.

The design property that matters: **the notification carries no data.** So a
missed notification is harmless — the next one catches up — and a duplicate is
harmless too. The payload cap is 8000 bytes, which would be a problem if I were
shipping events through it; because it's only an id, it never is.

### "Why not Kafka / Redis / a queue?"

One writer, a handful of readers, and the data has to outlive the run because
it's the product's history. That's a table. A queue would add a second system
that needs the same durability I'd still have to build in Postgres anyway.

### "What's the SSE gotcha?"

HTTP/1.1 keep-alive with no `Content-Length`. The browser and curl both sat
there waiting for a body length that never came. Needed `Connection: close` and
`self.close_connection = True` on the handler. Cost me a while, and the symptom
was "it hangs", which points at everything.

---

## 4. The critic subagent

### "Why a subagent instead of another prompt?"

A model can't review its own work from inside the context that produced it. It
has the reasoning that led to the mistake still in front of it, so it rationalises
rather than reviews. The critic gets a **fresh context window** — it sees the
finished plan and nothing else.

Two other choices in there:

- **Read-only tools** (`Read`, `Glob`, `Grep`). A reviewer that can edit stops
  being a reviewer.
- **Judge at least as strong as the worker.** A cheaper judge is a cheaper
  judge, not a cheaper review.

### "How do you stop a critic loop burning money?"

Two rounds, and — the part I'd actually lead with — **this is enforced in a hook,
not asked for in the prompt.** CLAUDE.md used to say "review at most twice". The
model mostly obeyed. "Mostly" is the problem: a prompt can't count, and a model
mid-revision has every incentive to try once more. Now a counter in a
`PreToolUse` hook refuses the third delegation.

### "How do you know the critic is worth its cost?"

It catches things the validator structurally can't — pacing, whether the plan
answers what was asked, a day that's technically valid and practically
unpleasant. The division is explicit and it's the thing I'd defend:

> **Code owns facts. The model owns judgement.**

The validator checks arithmetic, day counts, schema. The critic is told, in its
own prompt, *not* to check any of that. Overlap is waste: you pay a model to do
what an `assert` does for free, and you get a less reliable answer.

---

## 5. MCP

### "What is MCP, really?"

JSON-RPC 2.0 over stdin/stdout. `initialize`, `notifications/initialized`,
`tools/list`, `tools/call`. I wrote one by hand — about 200 lines, stdlib only —
specifically so it would stop being magic.

### "Why two servers?"

Because they hold different *kinds* of knowledge, and merging them would be a bug:

| | `trip-memory` (mine) | `memory` (official) |
|---|---|---|
| holds | plans the agent **wrote** | facts the agent **checked** |
| trust | prior estimates | verified, with a date |
| access | read-only | read + append |

The problem was concrete: the agent had priced Goa three separate times from
scratch — ₹7,460, ₹13,500, ₹9,340 — while every prior plan sat unread on disk.

### "Did it help?"

Same prompt: 154s → 103s, cost flat. A third faster on *three more turns*,
because the extra turns are cheap lookups replacing expensive web research, and
the output came back with real place names lifted from earlier plans.

The argument isn't "more tools". It's that **work the agent already did stopped
being thrown away.**

### "Any MCP gotchas?"

- **stdout *is* the protocol.** One stray `print()` corrupts the stream and the
  client drops your server with an error that never mentions your print. Logging
  goes to stderr.
- **A server that fails to start doesn't fail the run** — it silently isn't
  there. You have to check `status` on the init event.
- Tools are namespaced `mcp__<server>__<tool>` and need permitting under the
  full name.
- Permissions are **append-only**: six memory tools allowed, the three `delete_*`
  explicitly disallowed. Shared state that outlives a run shouldn't be erasable
  by an unattended process having a bad day.

---

## 6. Hooks and enforcement

### "What's a hook and why do you need one?"

The difference between a request and a rule.

```
prompt = "please don't"            → a request the model may decline
hook   = the call does not happen  → our code, our verdict, no vote
```

Three guards: no `sleep` (the busy-wait), the two-round review cap, and the
validator — which now runs automatically on every write of `trip.json`, so
validation stopped being something the model could forget.

That last one is the pattern worth naming: **if correctness depends on the model
remembering a step, it isn't enforced.** Move it into the harness.

### "What surprised you about hooks?"

Two things, both operational.

1. **A broken hook is fail-closed.** I had a bad path in a hook command. It
   didn't warn — it *denied the tool call*, fed the error to the model, and the
   model stopped and asked the user what to do. In an unattended run that's a
   dead run. So every guard is wrapped: any unexpected exception exits 0 and
   allows. A guard I got wrong must not be able to take the agent down.
2. **Settings are discovered relative to the cwd.** My subprocess runs in
   `workspace/`, one level below the repo, so the repo's hooks were silently
   absent — they never fired and nothing said so. Fixed with an explicit
   `--settings <abs path>`, the same shape as `--mcp-config`.

Generalised: **ambient discovery is cwd-dependent and therefore not a contract.
Pass the path.**

### "Could the model get around your hooks?"

Not these ones, because they're enforced in my process, not its context. It can't
edit `settings.json` to disable them mid-run — and if it rewrote the file, the
loaded config wouldn't change.

But I'd concede the general point: hooks guard *tool calls*. They don't guard
reasoning. A hook can stop `sleep`; it can't stop a plan that's confidently
wrong. That's what the critic is for, and the critic is a model, so it's
probabilistic. There is no layer here that makes the output correct — just
layers that make specific failures impossible.

---

## 7. Turns, cost, and reading a trace

### "What's a turn?"

One top-level tool call, plus one for the final text answer. Parallel tool calls
each count. A subagent's internal turns don't count against the parent.

I know this because a run died at a 30-turn limit and I had to account for all 31.

### "Tell me about that run."

Run 13 hit `error_max_turns`: 31 turns, 329 seconds, 54 cents, no output. About
19 of those turns were waste, from four causes — **and three were my bugs:**

1. Last run's `trip.json` was still in the workspace, so `Write` was refused
   ("file not read yet"). It read a 4-day Meghalaya plan and *edited it into* a
   3-day Goa plan. ~4 turns, plus every stale field was a chance to survive.
2. It used `SendMessage` and `ListAgents` to poll for the critic — tools I'd
   never allowed. ~7 turns of busy-waiting.
3. It resumed the previous critic instead of starting a fresh one, destroying the
   whole point of the critic.
4. The budget was genuinely a bit tight.

I fixed 1–3 and raised the limit **last**. The rule I'd take anywhere:

> **When an agent burns its budget, read the trace before raising the limit.**

Raising it first would have hidden three bugs and doubled the bill.

### "You said tools you never allowed. Explain."

That's the subtlest thing I learned here. `--allowedTools` governs **permission**,
not **availability** — it only decides what runs without prompting. A tool that
never prompts runs whether or not it's in the list. Removing a tool takes
`--disallowedTools`.

So I had the mental model exactly backwards: I thought the allow list was the
toolset. It's the no-prompt list. Three concepts, not one:

```
exists  →  what the harness ships
allowed →  what runs without asking a human
removed →  what cannot run at all
```

### "How do you control spend?"

`--max-turns` as the hard ceiling, model choice per run (haiku for structure
work, sonnet when judgement matters), and every run's cost stored so I can query
it. But the honest answer is that an in-process limit is only as durable as the
process — the real guarantee is a provider-side budget.

---

## 8. Security

### "What's the isolation trap?"

Launch Claude Code as a subprocess with no flags and it inherits the
*developer's* setup — every MCP server, plugin and command they have connected.
Measured on my machine: 107 tools, 15 MCP servers including my work Slack and
Gmail, a ~40k-token system prompt on every turn, and 10 cents to write a 6-line
file.

Three consequences, in the order they should worry you:

1. **Security** — my trip planner's agent could read my work Slack.
2. **Reproducibility** — it behaves differently on every machine.
3. **Cost** — you pay for a 40k-token prefix you never asked for.

Fixed by `--setting-sources project --strict-mcp-config`: this repo's config,
and nothing ambient.

The transferable version: **a subprocess inherits more than you think, and
"works on my machine" is sometimes a security finding.**

### "How would you deploy this publicly?"

I wouldn't expose live runs. A public endpoint that launches an agent is an
unmetered spend endpoint — ~20 cents and 100 seconds a click, against my key.

So the deployed demo is **replay-only**: the real trace UI over real stored runs
from Postgres, re-streamed from the event log. Zero cost per visitor, no API key
in the container, and it shows the interesting part — the planner → tool →
critic → hook trace — which is what someone evaluating this actually needs to
see. Live launching is behind an env flag that's off in production.

That's not a compromise forced by hosting; the event log made it nearly free.

---

## 9. The ones to have ready

### "What would you do differently?"

- **Store events from turn one.** I got this right here, and only because I'd
  been burned before. It's the decision everything else rested on.
- **Build the trace UI earlier.** Every bug in this project was found by reading
  a trace. I spent the first checkpoint reading NDJSON in a terminal.
- **Reach for enforcement sooner.** I wrote "review at most twice" in a prompt
  and believed it for three checkpoints. The hook took forty minutes.

### "What's the weakest part?"

The critic is a model judging a model, so quality is probabilistic and I have no
eval set for it — I can tell you it catches things, I can't give you a number. If
I kept going, that's next: a fixed set of plans with known flaws, and a measure
of how many the critic actually finds. Right now "the critic helps" is a belief,
not a measurement.

### "Why should I care about any of this?"

Because the part that transfers isn't Claude Code. It's that I had to govern a
system I didn't control: capture its behaviour durably, give it exactly the
capabilities it needs and no more, separate what the code must guarantee from
what a model may judge, and enforce the invariants where they can't be argued
with. That's the same problem as integrating any third-party system that does
real work on your behalf. The agent just makes it obvious.

---

## Numbers to have memorised

| | |
|---|---|
| integration size | ~280 lines (`runner.py`) |
| the inherited setup | 107 tools, 15 MCP servers, ~40k-token prefix, $0.0993 for 6 lines |
| run 13 (broken) | 31 turns · 329s · $0.5391 · died at max turns |
| run 14 (fixed) | 13 turns · 154s · $0.2014 |
| run 15 (+ memory) | 16 turns · 103s · $0.1997 |
| wasted turns in run 13 | ~19, from 4 causes, 3 of them mine |
| review cap | 2 rounds, enforced in a hook |
| memory permissions | 6 tools allowed, 3 `delete_*` disallowed |
