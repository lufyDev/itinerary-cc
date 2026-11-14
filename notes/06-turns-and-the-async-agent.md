# 06 — Turns, and the subagent that isn't synchronous

Run 13 died at `error_max_turns`: 31 turns, 329 seconds, $0.5391, **no final
answer at all**, and a half-written `trip.md` left on disk. Working out why
corrected two things I had believed.

## What a turn actually is

Measured across every run in the database — `num_turns` against the event log:

| run | top-level tool calls | + 1 | reported turns |
|---|---|---|---|
| 3 | 3 | 4 | **4** ✓ |
| 6 | 6 | 7 | **7** ✓ |
| 7 | 8 | 9 | **9** ✓ |
| 8 | 6 | 7 | **7** ✓ |
| 9 | 9 | 10 | **10** ✓ |
| 10 | 10 | 11 | **11** ✓ |
| 11 | 18 | 19 | **19** ✓ |
| 12 | 22 | 23 | **23** ✓ |
| 13 | 32 | 33 | **31** ✗ (cut mid-turn) |

> **A turn is one tool call, plus one for the final text answer.**

Not one message. Some assistant messages carry **two or three tool calls in
parallel** and each still counts: run 10 had 8 messages, 10 tool calls, 11
turns. A subagent's own tool calls do **not** count against the parent.

`--max-turns` is a dead-man's switch — `if (++i > N) break;` — so a stuck agent
cannot bill you forever. It is a hard kill, not a graceful stop: no final
report, exit code 1, `subtype: error_max_turns`, and whatever was half-written
stays half-written.

## Why run 13 burned 31 turns

About 19 of them were waste, from four causes. Three were **our** bugs.

**A. It could not find the schema (~4 turns).** `cwd` is `workspace/`, but
`CLAUDE.md` said "matching `schema/trip.schema.json`" — a path relative to the
repo root. It tried the wrong path, then `Read` a directory (`EISDIR`), then
`ls`, then `find`. Earlier runs guessed `../` correctly and got lucky.

**B. The workspace still held the last trip (~4 turns).** `Write` was refused
("File has not been read yet"), so it read a 4-day Meghalaya plan and *edited
it into* a 3-day Goa plan. Slower, and every leftover field was a chance to
survive into the new plan.

**C. The validator caught its arithmetic twice (~4 turns).** Working as
designed — haiku cannot reliably add a budget, which is exactly why that check
is code. But each catch costs 3 turns. **Your quality gates have a turn price.**

**D. It busy-waited for the critic (~7 turns).** The expensive one:

```
SendMessage → resume the critic
ListAgents  → done yet?
Bash sleep 8
ListAgents  → done yet?
Bash sleep 15
```

## Correction: the `Agent` tool is asynchronous

I had assumed `Agent` blocks — call it, get the report, one turn. **It does
not.** A subagent runs in the background. The parent is expected to *end its
turn*; Claude Code emits a `result` and wakes the parent when the report lands.

The proof was three `result` events in one run, which I found only because the
numbers looked impossible:

```
seq 151  num_turns=7  duration=93382ms  "...the trip-critic review is still
                                          running in the background..."
seq 152  num_turns=5  duration=53308ms  "...the second critic review is
                                          running in the background now..."
seq 153  num_turns=1  duration=7224ms   "...I've used both review rounds."
```

One run, three segments. So run 13's polling was the model's clumsy attempt to
handle something genuinely asynchronous — not a mistake about which tool to
call. Removing `SendMessage` and `ListAgents` does not make delegation
synchronous; **it removes the only way to busy-wait**, leaving the correct
behaviour (end the turn) as the only option.

## Two bugs this exposed in our own code

**1. `finish_run` overwrote instead of accumulating.** It fired on every
`result`, so the *last* segment won: run 14 was recorded as **1 turn, 7.2
seconds** for a run that actually took 13 turns and 154 seconds. Now
`accumulate_result` folds segments — turns, duration and tokens add up; cost is
the session total so take the latest; the answer is the final segment's.

**2. The run was marked finished at the first `result`.** Worse than wrong
numbers: `follow()` stops tailing the moment status leaves `running`, so
**every browser would have disconnected mid-run** while the agent kept working.
The status is now set in `close_run`, in the `finally` block, once the
subprocess has actually exited — the first moment we genuinely know how it went.

Both are the same mistake: *treating "the model produced a result" as "the run
is over."* Those are different events, and only the process exit is authoritative.

### And the fix was verified without re-running anything

Run 14's row was wrong, but its three `result` events were all in `events` with
their raw payloads. One statement rebuilt the row:

```sql
WITH agg AS (SELECT run_id, sum((payload->>'turns')::int) AS turns, ...
             FROM events WHERE type='done' GROUP BY run_id)
UPDATE runs r SET turns = agg.turns, ... FROM agg
WHERE r.id = agg.run_id AND agg.segments > 1;
```

Third time the checkpoint-2 decision has paid for itself.

## The five fixes

1. **`prepare_workspace()`** — archive the previous run's files into
   `workspace/archive/<timestamp>/` before launch. Every run starts on a clean
   desk, so `Write` works and nothing stale can leak forward.
2. **Correct paths in `CLAUDE.md`** — a table saying where it is
   (`workspace/`) and that the contract and validator are at `../`. Plus "do
   not go looking for these with `find`."
3. **`--disallowedTools SendMessage ListAgents`**, and `CLAUDE.md` now says
   every review is a brand-new `Agent` call, never a resumed one, and that
   `sleep` is always the wrong answer.
4. **`MAX_TURNS` 30 → 45** — last, and only after the waste was gone.
   Otherwise you are paying more for the same waste.
5. **Say when output is untrustworthy** — a non-`success` run is flagged in the
   web UI and in `runs.py show`: it was stopped mid-step, so the files on disk
   are probably half-written and may disagree with each other.

## The result, same prompt

| | run 13 (before) | run 14 (after) |
|---|---|---|
| status | `error_max_turns` | **success** |
| turns | 31 | **13** |
| time | 329s | **154s** |
| cost | $0.5391 | **$0.2014** |
| failed tool calls | several | **0** |
| `find` / `sleep` / polling | yes | **0** |
| final answer | none | full, with 5 disclosed objections |

**58% fewer turns, 63% cheaper, and it finished.** The turn budget was never
really the problem — the waste was. Raising the cap without fixing the causes
would have bought a more expensive failure.

## The transferable lesson

Three of the four causes were **our** fault, not the model's: wrong paths in
the prompt, a dirty working directory, and a tool available that enabled a bad
pattern. The agent was coping with a badly set-up environment.

> When an agent burns its budget, read the trace before raising the limit.
> Most of what looks like the model being dumb is the harness being sloppy.

## Things to play with

1. `SELECT run_id, count(*) FROM events WHERE type='done' GROUP BY 1;` — find
   every multi-segment run. How often does the agent park and wait?
2. Put a stale `trip.json` back in `workspace/` by hand and comment out
   `prepare_workspace()`. Watch the read-then-edit dance return.
3. Set `MAX_TURNS = 8` and run. You get `error_max_turns` on purpose — now go
   look at the workspace and see exactly how broken half-written output is.
4. Add `turns` and `segments` to `runs.py models`. Which model needs the most
   turns for the same job? That is a better cost signal than price per token.
5. Make the turn budget a column — record `max_turns` on the run row, so a
   future you can tell "hit the cap" apart from "the cap was low that week."
