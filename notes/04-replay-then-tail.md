# 04 — Replay, then tail

Checkpoint 3 is the web trace UI. It is small, because checkpoint 2 did the
hard part: **the browser never talks to the subprocess.** It reads rows.

```
browser ──POST /api/runs──► worker thread ──► claude code
                                  │
                                  └── db.record ──► postgres
                                                      │  NOTIFY
browser ──GET  /stream?after=N──► db.follow ◄─────────┘
             (replay, then tail)
```

Producing and consuming are completely decoupled. The worker thread that runs
the agent **drains the event stream and throws it away** — it is not the one
rendering. Every browser reads from Postgres. That one fact gives us, for free:

- refresh mid-run and lose nothing
- two tabs on the same run, neither of which started it
- a run that keeps going after you close the browser
- deep links (`/#run=7`) that still work tomorrow

## The one function that matters: `db.follow`

```python
while True:
    for row in _events_after(conn, run_id, last):   # 1. catch up
        last = row["seq"]
        yield {**row["payload"], "seq": row["seq"]}

    if run["status"] != "running":                  # 2. done?
        yield {"type": "_end", "run": ...}; return

    for _ in conn.notifies(timeout=heartbeat, stop_after=1):
        pass                                        # 3. sleep until something changes
```

Catch up, check, wait, repeat. **Replay and tail are the same loop** — there is
no "switch to live mode" step, which is exactly why there is no gap and no
duplicate at the join. The client's `after=<last seq it saw>` is the only state
involved.

## LISTEN/NOTIFY, and why the payload is just an id

The alternative is polling: `SELECT ... WHERE seq > $1` every 500ms per client.
It works, but it is a query per client per tick forever.

`NOTIFY` pushes instead. A trigger fires on every insert into `events`:

```sql
PERFORM pg_notify('run_changed', NEW.run_id::text);
```

**The payload is only the id, never the event.** `pg_notify` caps payloads at
8000 bytes and a tool result blows straight past that. So the notification is a
*doorbell*, and the listener does a `SELECT` to see who rang.

That is also what makes it correct rather than merely fast: because the read is
always `seq > last_seen`, a client that misses a notification — or connects an
hour late — still catches up. **The notification is an optimisation; the SELECT
is the truth.** Design streaming this way and dropped messages stop being bugs.

Measured: with the heartbeat set to 30s, events still arrived at +0.42s, +0.83s
and +1.24s. Nothing was polling.

## Three things that bit me

**1. `COALESCE(NEW.run_id, NEW.id)` does not work in plpgsql.** I wanted one
trigger function for both tables. But plpgsql resolves the *field reference*
itself, so a field the record type does not have is an **error**, not a NULL
that COALESCE can absorb:

```
record "new" has no field "run_id"
```

Branch on `TG_TABLE_NAME` instead.

**2. SSE hangs without `Connection: close`.** Under HTTP/1.1 keep-alive, a
response with no `Content-Length` has no way to say "that was all" — so the
client waits forever. `curl` hung; the browser would never have fired its
handler. Setting `self.close_connection = True` and sending `Connection: close`
is what ends the stream. Closing the socket *is* the terminator.

**3. I tested stale code for twenty minutes.** My `pkill -f ".venv/bin/python
server.py"` matched nothing, because the real argv is the framework Python path
that `.venv/bin/python` points at. So the old server survived, the new one died
on `Address already in use` — into a log I did not read — and I "verified" a
change that was never loaded. **Check the port, not the pkill.**

## A measurement that changed the design

Looking at a finished run's event mix:

```sql
SELECT payload->>'kind', payload->>'subtype', count(*) FROM events
WHERE run_id = 6 GROUP BY 1,2 ORDER BY 3 DESC;
```

→ **47 `system/thinking_tokens` events**, versus 21 real ones. Claude Code emits
one roughly every 200 thinking tokens. As `meta` they were 47 dead rows. But
that is the *only progress signal available while the model reasons without
emitting text* — so `normalise` now names them `progress`, and both renderers
collapse them into one line that updates in place (`thinking… 4200 tokens`).

This is the probe→normalise loop from checkpoint 1 happening again: **look at
what the protocol actually sends before deciding what it means.** The data told
me there was a feature hiding in the noise.

## Why stdlib `http.server` and not FastAPI

In a project about understanding what is actually happening, a framework would
hide the two things worth seeing: that SSE is just `data: <json>\n\n` written to
a socket you keep open, and that **each streaming client occupies a thread**.
`ThreadingHTTPServer` makes the second one impossible to ignore — it is also
the honest limit of this design, and the reason a real deployment would use
async (one event loop, thousands of open streams).

## If checkpoint 3 had to be built without Claude Code

**100% identical.** Not "mostly" — there is nothing agent-specific in this
checkpoint at all. `server.py`, `db.follow`, the SSE protocol, the triggers, the
page: every line would be the same if the events came from a hand-written
LangGraph loop, a cron job, or a CSV importer.

Checkpoint 1 was ~90 lines of Gen-2-specific code. Checkpoints 2 and 3 are
~600 lines of code that has nothing to do with which generation you are in.

> That ratio **is** the argument. Gen 2 does not make you a smaller engineer —
> it moves your engineering to where the product is.

The honest counterpoint: Gen 2 picked the event vocabulary for you. `progress`
exists because Claude Code chose to emit thinking-token ticks. Hand-built, you
would decide your own granularity — more control, more to design.

## Things to play with

**See the decoupling for yourself:**

1. Start a run in the UI, then **hard-refresh mid-run** (cmd-shift-R). The whole
   trace comes back and keeps going. Now do the same in checkpoint 1's terminal.
2. Open the same run in **two tabs**. Both tail it. Neither started it.
3. Start a run, then **close the browser entirely**. Reopen 60s later and click
   the run — it either finished without you or is still going.
4. Start a run in the UI, then watch it from the terminal at the same time:
   `.venv/bin/python runs.py show <id>` — a third consumer, no code changes.

**Break the streaming on purpose:**

5. In `server.py` change `Connection: close` back to `keep-alive` and remove
   `self.close_connection = True`. The UI stops showing the summary, because the
   browser never sees the stream end. That is bug #2 above, reproduced.
6. Drop the triggers (`DROP TRIGGER events_notify ON events;`) and run again.
   Events now appear only every 10s — the heartbeat wake-up — proving the
   doorbell was doing the work. Re-apply with `.venv/bin/python db.py`.
7. Set `heartbeat=1.0` in `db.follow` and drop the triggers: you have rebuilt
   polling. Compare how it feels.

**Extend it:**

8. Add a **stop button**: a `POST /api/runs/<id>/cancel`. You will discover the
   hard part immediately — the HTTP layer has no handle on the subprocess, by
   design. You need a registry of `run_id → Popen`. Think about what that means
   for running the server on two machines.
9. Add `?model=haiku` filtering to the run list, and a column showing cost
   relative to the most expensive run.
10. Show the `meta` events behind a toggle. They are already in Postgres —
    this is a rendering change only, which is the point of storing everything.

## Where this is going

Checkpoint 4 is a **critic subagent** in `.claude/agents/`. Right now the only
quality gate is `validate_trip.py`, which checks arithmetic and structure — it
cannot tell you the plan is boring or that 40 minutes is not enough for a fort.
A subagent gets a fresh context window and one job. That is the piece
ItineraryAI had and this still does not.
