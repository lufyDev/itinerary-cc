"""
Export real runs to a file, and load them into an empty database.

Why this exists
---------------
The public deployment is read-only: it replays runs instead of starting them
(see READONLY in server.py). A read-only server with an empty database shows a
visitor nothing, so the runs have to travel with the repo.

Not a database dump -- a dump ties the demo to one Postgres version and cannot be
read by a human or reviewed in a diff. This is a gzipped JSON file of exactly the
rows that matter, and it is the only reason the deployment needs no API key, no
`claude` binary and no money.

    python3 scripts/seed.py export 13 14 15 16 17    # from my machine's DB
    python3 scripts/seed.py load                     # into wherever DSN points
    python3 scripts/seed.py load --force             # replace runs already there

`load` is idempotent: a run already present is skipped, so a redeploy that runs
it again is harmless. Ids are preserved on purpose -- `/#run=17` is a link people
paste, and a seed that renumbered would break every one of them.
"""
import gzip
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db                                                  # noqa: E402

SEED = Path(__file__).resolve().parent.parent / "demo" / "seed.json.gz"

RUN_COLS = [
    "id", "task", "model", "isolated", "cwd", "session_id", "status",
    "started_at", "finished_at", "turns", "duration_ms", "cost_usd",
    "tokens_in", "tokens_out", "cache_read", "answer", "error",
]


def export(ids: list[int]) -> int:
    with db.connect() as conn:
        runs = conn.execute(
            f"SELECT {', '.join(RUN_COLS)} FROM runs WHERE id = ANY(%s) ORDER BY id",
            (ids,),
        ).fetchall()
        if not runs:
            print(f"no runs matching {ids}", file=sys.stderr)
            return 1

        events = conn.execute(
            """SELECT run_id, seq, type, at, payload FROM events
               WHERE run_id = ANY(%s) ORDER BY run_id, seq""",
            (ids,),
        ).fetchall()

    payload = {
        "note": "Real itinerary-cc runs, exported for the read-only demo. "
                "Timestamps are preserved so the trace can be replayed at its "
                "original pace.",
        "runs": [dict(r) for r in runs],
        "events": [dict(e) for e in events],
    }

    SEED.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, default=str, separators=(",", ":")).encode()
    with gzip.open(SEED, "wb", compresslevel=9) as f:
        f.write(body)

    print(f"exported {len(runs)} runs, {len(events)} events")
    print(f"  {SEED}  {SEED.stat().st_size / 1e6:.2f} MB gz "
          f"(from {len(body) / 1e6:.2f} MB json)")
    return 0


def load(force: bool = False) -> int:
    if not SEED.is_file():
        print(f"no seed file at {SEED}; run `export` first", file=sys.stderr)
        return 1

    with gzip.open(SEED, "rb") as f:
        payload = json.loads(f.read())

    runs, events = payload["runs"], payload["events"]
    db.init()                                   # tables may not exist yet

    with db.connect() as conn:
        present = {r["id"] for r in conn.execute("SELECT id FROM runs").fetchall()}
        wanted = {r["id"] for r in runs}
        if force and (clash := wanted & present):
            # ON DELETE CASCADE takes the events with it.
            conn.execute("DELETE FROM runs WHERE id = ANY(%s)", (sorted(clash),))
            present -= clash

        todo = [r for r in runs if r["id"] not in present]
        if not todo:
            print(f"all {len(runs)} seed runs already present; nothing to do")
            return 0

        ids = {r["id"] for r in todo}
        cols = ", ".join(RUN_COLS)
        marks = ", ".join(["%s"] * len(RUN_COLS))
        for r in todo:
            conn.execute(
                f"INSERT INTO runs ({cols}) VALUES ({marks}) ON CONFLICT DO NOTHING",
                [r[c] for c in RUN_COLS],
            )

        n = 0
        for e in events:
            if e["run_id"] not in ids:
                continue
            conn.execute(
                """INSERT INTO events (run_id, seq, type, at, payload)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (e["run_id"], e["seq"], e["type"], e["at"],
                 db.Jsonb(e["payload"])),
            )
            n += 1

        # BIGSERIAL does not know about ids we inserted by hand, so the next
        # real run would collide. Without this the local DB is fine and a seeded
        # one breaks on first write -- the kind of bug that only shows up in
        # the environment you cannot attach a debugger to.
        conn.execute("SELECT setval(pg_get_serial_sequence('runs', 'id'), "
                     "GREATEST((SELECT MAX(id) FROM runs), 1))")
        conn.execute("SELECT setval(pg_get_serial_sequence('events', 'id'), "
                     "GREATEST((SELECT MAX(id) FROM events), 1))")

    print(f"loaded {len(todo)} runs, {n} events "
          f"(skipped {len(runs) - len(todo)} already present)")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] not in ("export", "load"):
        print(__doc__)
        return 1
    if args[0] == "export":
        ids = [int(a) for a in args[1:] if a.isdigit()]
        if not ids:
            print("usage: seed.py export <run id> [<run id> ...]", file=sys.stderr)
            return 1
        return export(ids)
    return load(force="--force" in args)


if __name__ == "__main__":
    sys.exit(main())
