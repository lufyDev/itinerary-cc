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

.venv/bin/python main.py "2 days in Goa for 2, budget 18000 INR, beaches and food"
.venv/bin/python runs.py list              # every run, cost and status
.venv/bin/python runs.py show 3            # replay a run from the database
.venv/bin/python runs.py models            # cost/latency per model, measured
```

| | |
|---|---|
| `runner.py` | the entire integration: launch, read NDJSON, translate events |
| `db.py` | writes every event to Postgres on its way past, then reads it back |
| `runs.py` | query what the agent has already done, without re-running it |
| `main.py` | terminal renderer — unchanged by the database landing under it |
| `.claude/CLAUDE.md` | what a good itinerary is — replaces per-node prompt assembly |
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

Next: a web trace UI that replays a run from Postgres and then tails it live.
