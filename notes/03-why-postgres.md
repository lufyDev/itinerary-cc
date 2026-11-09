# 03 — Why Postgres, when we already have a live stream

## The question

> Isn't it better to stream events from Claude Code live, as we are doing now?

Streaming is not wrong. It is just **not durable**. What checkpoint 1 has is a
*pipe*, and a pipe has one property that decides this argument: **reading it
consumes it.** Once `main.py` prints an event, no code can ever see that event
again.

Things checkpoint 1 cannot answer, at any price:

| Question | Why the pipe can't answer |
|---|---|
| What did run #7 cost? | scrollback, if the terminal is still open |
| Show me yesterday's Goa trip | gone |
| Is Haiku actually cheaper here? | re-run both, every time you wonder |
| Which tool fails most? | nothing counted |
| User refreshes the browser mid-run | the only copy of history was the DOM they destroyed |
| Two users at once | no way to tell whose events are whose |

The last two are the forcing function. **A web UI over a live-only stream is
broken by design.**

## It is not stream *or* database. It is both.

```
claude code ──NDJSON──► runner.normalise ──┬──► INSERT into postgres   (truth)
                                           └──► yield to the renderer  (live)

browser on load:   GET /runs/7/events?after=-1   → replay from postgres
browser from then: SSE                           → live tail
```

**Write first, then forward.** Same reason a chat app persists the message
*and* emits on the socket, rather than only emitting. The DB is the source of
truth; the stream is an optimisation so nobody has to poll.

## The shape of the change

One wrapper. `main.py`'s rendering code did not change at all:

```python
events = runner.run(task, WORKSPACE, isolated=isolated)
if use_db:
    events = db.record(events, task=task, model=runner.DEFAULT_MODEL, ...)

for ev in events:        # identical body to checkpoint 1
```

`db.record` is **a generator that consumes a generator** — the Python idiom
that matters most in this project. It sits in the middle of the stream, writes
each event as it passes, and yields it onward with `run_id`/`seq` attached:

```python
for ev in events:
    save_event(conn, run_id, seq, ev)   # durable first
    seq += 1
    yield {**ev, "run_id": run_id, "seq": seq - 1}   # then onward
```

In Node this is a `Transform` stream, or an async generator wrapping another
async generator. Same idea: a stage you can insert without rewriting either end.

## Three details that are easy to get wrong

**1. The run row is inserted *before* the subprocess starts.** If `claude`
fails to launch, there is still a row saying someone tried. A trace that only
exists on success is useless for debugging failures.

**2. `finally` closes out the run.** A row left `status = 'running'` is a lie —
it means "in progress" forever. So:

```python
finally:
    fail_run(conn, run_id, crashed or "stream ended without a result event")
```

…and `fail_run`'s SQL ends with `AND status = 'running'`, so it cannot clobber
a run that already finished successfully. **Both halves are needed.** Without
the guard, every good run would be overwritten as an error on the way out.
Tested with a synthetic stream that raises mid-way: 3 events committed, status
`error`, message `RuntimeError: subprocess died`.

**3. `except BaseException`, not `except Exception`.** Ctrl-C raises
`KeyboardInterrupt`, which is *not* an `Exception` in Python. Catch the narrow
one and an interrupted run stays `running` forever.

## The schema, and why it stops where it does

Two tables. `runs` is the summary (one row per invocation, with cost and
timing promoted to real columns because every query touches them). `events` is
the trace: `(run_id, seq, type, at, payload JSONB)`.

**There is no `tool_calls` table, and that is deliberate.** The normalised
event goes into JSONB *with its original `raw` event still inside it*. So a
question nobody designed a column for is still answerable:

```sql
SELECT run_id, seq, payload -> 'input' ->> 'command'
FROM events
WHERE type = 'tool_start' AND payload ->> 'name' = 'Bash';
```

Reach for a real column only when a query gets written often enough to hurt.
One expression index does the common case:

```sql
CREATE INDEX events_tool_name_idx ON events ((payload ->> 'name'))
    WHERE type = 'tool_start';
```

(A *partial* index — it only covers the rows that can match, so it stays small.
Mongo can do this too; the pattern is just more visible in SQL.)

## What this unlocked immediately

`runs.py`, which re-runs nothing:

```
list     recent runs, with cost and status
show 3   replay run 3 FROM THE DATABASE -- byte-identical to the live stream
models   avg cost / secs / turns, grouped by model and isolation
tools    which tools get used, via the expression index
spend    per-day cost, and the running total
```

`models` is the one to notice. In checkpoint 1, "is Haiku good enough?" meant
re-running and eyeballing a terminal. Now it is a `GROUP BY`. **You stop
remembering what the agent did and start querying it** — which is also the only
way `ab_test.py` becomes more than a one-off script.

## If checkpoint 2 had to be built without Claude Code

**Almost all of it is unchanged.** This is the important lesson of the whole
project, and it lands here rather than in checkpoint 1.

| Piece | Gen 1 (hand-built agent) | Gen 2 (Claude Code) |
|---|---|---|
| `schema/db.sql` | identical | identical |
| `db.record` tee | identical | identical |
| `runs.py` queries | identical | identical |
| `finally` / crash handling | identical | identical |
| What produces the events | your own loop emits them | normalised off stdout |

Only the last row differs, and only in `runner.py`, which checkpoint 2 did not
touch. **Gen 2 deletes your *agent* code. It does not delete your *product*
code.** Persistence, querying, cost reporting and the UI are yours in both
worlds — which is exactly why they are where the remaining time should go.

Two things would be genuinely *harder* in Gen 1:

- **`cache_read` and `cost_usd` come free.** Claude Code's `result` event
  reports them. Hand-built, you assemble these from raw `usage` blocks per
  API call and maintain your own price table (mini-claude has `usage.py` —
  ~60 lines and it goes stale every time pricing changes).
- **`session_id` and `turns` are its accounting, not yours.** You would be
  defining "a turn" yourself, and it would not mean the same thing.

One thing would be *easier*: you would control event granularity. Claude Code
decides what it tells you. We get what the protocol emits — hence `meta` events
we store but never render.

## Things to play with

**Query, don't re-run — that's the point:**

1. `.venv/bin/python runs.py show 3` — compare it to the live terminal output.
   Identical, from rows.
2. `psql -d itinerary_cc` then
   `SELECT type, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC;`
   — see how many `meta` events you've been storing and never showing.
3. Find a question the schema wasn't designed for and answer it anyway:
   `SELECT payload -> 'raw' -> 'message' ->> 'id' FROM events WHERE type = 'text';`

**Prove durability:**

4. Start a run and hit **Ctrl-C** halfway. Then `runs.py list` — the run is
   `error`, not `running`, and `runs.py show <id>` replays everything that had
   happened before you killed it. Checkpoint 1 would have lost all of it.
5. Now break the guard on purpose: delete `AND status = 'running'` from
   `fail_run`, do a clean run, and watch a *successful* run get recorded as an
   error. Put it back.

**Make the comparison query earn its keep:**

6. Add the `--model` flag to `main.py` (still the best exercise in this repo),
   run the same task on `haiku` and `sonnet`, then `runs.py models`. You now
   choose a model with evidence instead of vibes.
7. Run the same task with `--inherited` and look at the `isolated` column in
   `runs.py models`. The cost trap from checkpoint 1, now measured
   automatically on every run instead of by a special script.

**Python/SQL practice:**

8. Add a `runs.py failures` command listing runs where `status = 'error'`,
   newest first, with the error text.
9. Add a `tool_result` error count to `runs.py tools` — a second column,
   `failures`, using `count(*) FILTER (WHERE ...)` over the `tool_result` rows.
10. Open two terminals and run two tasks at once. Then
    `SELECT run_id, count(*) FROM events GROUP BY 1;` — two interleaved traces,
    cleanly separated. That is the multi-user problem already solved, before
    the UI exists.

## Open question carried into checkpoint 3

The browser needs *replay then tail*. Replay is `get_events(run_id, after_seq)`
— already written. The tail is the open question: SSE straight off the live
generator, or `LISTEN/NOTIFY` on the Postgres side so a second browser tab can
attach to a run it did not start? The second is more honest and is what makes
"two users" actually work.
