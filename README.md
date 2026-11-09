# itinerary-cc

The same trip-planning problem as [ItineraryAI](https://www.itineraryai.in), built
the other way round: **Claude Code runs as a subprocess and owns the agent loop**,
and this repo supplies the domain and watches what happens.

ItineraryAI is Gen 1 — I wrote the loop, the tools, the critic and the retry logic
against raw LLM calls. itinerary-cc is Gen 2 — the loop is a product I launch.

```bash
python3 -m venv .venv            # macOS has python3, not python
.venv/bin/python main.py "2 days in Goa for 2, budget 18000 INR, beaches and food"
```

| | |
|---|---|
| `runner.py` | the entire integration: launch, read NDJSON, translate events |
| `.claude/CLAUDE.md` | what a good itinerary is — replaces per-node prompt assembly |
| `scripts/validate_trip.py` | deterministic checks; CLAUDE.md tells the agent to run them |
| `schema/trip.schema.json` | the contract the agent writes against |
| `notes/` | what I learned, in order |

Read [notes/01-the-inversion.md](notes/01-the-inversion.md) first — it has the
mapping from ItineraryAI's hand-built pieces to what replaced them, and the
measured cost of forgetting to isolate the subprocess.

Built in checkpoints; Postgres event capture and a web trace are next.
