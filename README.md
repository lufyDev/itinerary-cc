# itinerary-cc

The same trip-planning problem as [ItineraryAI](https://www.itineraryai.in), built
the other way round: **Claude Code runs as a subprocess and owns the agent loop**,
and this repo supplies the domain and watches what happens.

ItineraryAI is Gen 1 — I wrote the loop, the tools, the critic and the retry logic
against raw LLM calls. itinerary-cc is Gen 2 — the loop is a product I launch.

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
| `scripts/validate_trip.py` | deterministic checks; CLAUDE.md tells the agent to run them |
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

Next: hooks — the answer to "review at most twice" being a sentence in a
prompt rather than a rule.
