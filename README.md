# itinerary-cc

The same trip-planning problem as [ItineraryAI](https://www.itineraryai.in), built
the other way round: **Claude Code runs as a subprocess and owns the agent loop**,
and this repo supplies the domain and watches what happens.

ItineraryAI is Gen 1 — I wrote the loop, the tools, the critic and the retry logic
against raw LLM calls. itinerary-cc is Gen 2 — the loop is a product I launch.

> **What it cost in code:** the agent loop went from ~600 lines of LangGraph to
> ~90. The database, the event schema, the SSE endpoint, the UI and the domain
> rules did not shrink at all.
>
> **Gen 2 deletes your agent code, not your product code** — and hands you
> [hooks](notes/08-hooks.md) so you can write back, by hand, the enforcement
> that deleting the loop took away.

**What the harness actually governs**, which is the part worth reading the code for:

| Layer | Mechanism | The lesson |
|---|---|---|
| isolation | `--setting-sources project --strict-mcp-config` | without it the subprocess inherits the developer's 15 MCP servers, work Slack included |
| durability | Postgres `runs` + `events` (JSONB) | write the event, *then* forward it; stored raw payloads answered three questions I had not thought of yet |
| judgement | `trip-critic` subagent, fresh context, read-only | a model cannot review its own work from inside the context that produced it |
| capability | two MCP servers, append-only permissions | 154s → 103s, because work the agent already did stopped being thrown away |
| enforcement | three `PreToolUse`/`PostToolUse` hooks | if correctness depends on the model remembering a step, it is not enforced |

```bash
python3 -m venv .venv                      # macOS has python3, not python
.venv/bin/pip install -r requirements.txt
createdb itinerary_cc                      # needs postgresql running

.venv/bin/python server.py                 # web UI on http://127.0.0.1:8010
.venv/bin/python main.py "2 days in Goa for 2, budget 18000 INR, beaches and food"
.venv/bin/python runs.py list              # every run, cost and status
.venv/bin/python runs.py show 3            # replay a run from the database
.venv/bin/python runs.py models            # cost/latency per model, measured
```

The browser never talks to the subprocess -- it reads rows and waits on
Postgres `LISTEN`. So you can refresh mid-run and lose nothing, open the same
run in two tabs, or close the browser and come back to a finished trip.

| | |
|---|---|
| `runner.py` | the entire integration: launch, read NDJSON, translate events |
| `db.py` | writes every event to Postgres on its way past, then reads it back |
| `runs.py` | query what the agent has already done, without re-running it |
| `server.py` | stdlib HTTP + SSE: replay a run from Postgres, then tail it live |
| `static/index.html` | the trace UI -- run list, live trace, cost summary |
| `main.py` | terminal renderer — unchanged by the database landing under it |
| `.claude/CLAUDE.md` | what a good itinerary is — replaces per-node prompt assembly |
| `.claude/agents/trip-critic.md` | a critic with its own context window, read-only tools, pinned to sonnet |
| `mcp/trip_memory.py` | an MCP server written by hand, stdlib only — past plans as institutional memory |
| `.mcp.json` | two servers: mine, plus the official knowledge-graph server |
| `hooks/guard.py` | three guards: no busy-wait, a review cap that counts, automatic validation |
| `.claude/settings.json` | where the hooks are registered — loaded by absolute path, not discovered |
| `scripts/validate_trip.py` | deterministic checks; a `PostToolUse` hook runs them on every write |
| `scripts/seed.py` | export real runs to `demo/seed.json.gz`, load them into an empty database |
| `Dockerfile` | the read-only replay deployment — no `claude` binary, no API key |
| `schema/trip.schema.json` | the contract the agent writes against |
| `schema/db.sql` | two tables: `runs` (summary) and `events` (JSONB trace) |
| `notes/` | what I learned, in order |

Read the notes in order:

1. [01-the-inversion.md](notes/01-the-inversion.md) — Gen 1 → Gen 2, the mapping
   from ItineraryAI's hand-built pieces, and the measured cost of forgetting to
   isolate the subprocess.
2. [02-how-it-works.md](notes/02-how-it-works.md) — HLD/LLD, who pays for the
   model, and Python for a Node developer.
3. [03-why-postgres.md](notes/03-why-postgres.md) — why a durable store beats a
   live-only stream, and what stays identical whichever generation you build in.
4. [04-replay-then-tail.md](notes/04-replay-then-tail.md) — the web UI;
   LISTEN/NOTIFY as a doorbell rather than a delivery mechanism, and the
   measurement that turned 47 dead rows into a progress bar.
5. [05-the-critic-subagent.md](notes/05-the-critic-subagent.md) — a critic with
   its own context window; what code should check versus what a model should,
   and why Gen 2 made the critic trivial and its loop bound advisory.

6. [06-turns-and-the-async-agent.md](notes/06-turns-and-the-async-agent.md) —
   what a turn actually counts, why a run died at `error_max_turns`, and the
   discovery that `Agent` is asynchronous (one run, three `result` events).

7. [07-mcp.md](notes/07-mcp.md) — MCP is JSON-RPC over stdin/stdout; a server
   written by hand next to one I didn't write, and why MCP costs more than a
   function call for your own tools and almost nothing for everyone else's.

8. [08-hooks.md](notes/08-hooks.md) — the difference between a request and a
   rule; three guards, the cwd bug that made them silently not run, and why a
   broken hook is fail-closed.

And if you are reading this before an interview:
[notes/interview-qa.md](notes/interview-qa.md).

## Deploying it

The public demo is **read-only**: it replays runs that already happened and will
not start new ones.

That is not a hosting compromise. A public endpoint that launches an agent is an
unmetered spend endpoint — about 20 cents and two minutes a click, with no
ceiling — and the interesting part of an agent is the trace, not the ability to
press go. Because every event was already in Postgres with its timestamp, a
finished run can be re-streamed at its original pace (`?pace=1`), which reads as
live and costs nothing.

So the container needs **no `claude` binary and no API key at all.** The safest
credential is the one that isn't there.

```bash
python3 scripts/seed.py export 13 14 15 16 17   # from a machine that has the runs
python3 scripts/seed.py load                    # into wherever DATABASE_URL points
```

| env var | does |
|---|---|
| `DATABASE_URL` / `ITINERARY_CC_DSN` | Postgres; ours wins, the first is what hosts inject |
| `ITINERARY_CC_READONLY=1` | refuse `POST /api/runs` with a 403 that explains itself |
| `ITINERARY_CC_REPLAY_SPEED` | replay multiplier, default 8 |
| `HOST` / `PORT` | `0.0.0.0` and the platform's port in a container |

The seeded runs are chosen to tell the story: **13** died at `error_max_turns`,
**14** is the same prompt after the traces were read, **15** adds MCP memory,
**17** is the full stack with hooks firing.
