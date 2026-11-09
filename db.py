"""
Durability layer. Checkpoint 2.

The design rule, and it is the whole point of this file:

    write to Postgres FIRST, then hand the event onward.

The database is the source of truth; the live stream is an optimisation so
nobody has to poll. If the process dies mid-run, everything up to that moment
is already committed and the run is marked `error` rather than left `running`.

Nothing in here knows what Claude Code is. It stores our normalised event
dicts, exactly as `runner.normalise` produced them.
"""
import json
import os
from pathlib import Path
from typing import Iterator, Optional

import psycopg
from psycopg.types.json import Jsonb

# `postgresql:///itinerary_cc` means "local socket, current OS user, that db".
# Override with ITINERARY_CC_DSN to point at a hosted Postgres later.
DSN = os.environ.get("ITINERARY_CC_DSN", "postgresql:///itinerary_cc")
SCHEMA = Path(__file__).parent / "schema" / "db.sql"


def connect() -> psycopg.Connection:
    """One connection, autocommit off. Callers use `with` to get a transaction."""
    return psycopg.connect(DSN, row_factory=psycopg.rows.dict_row)


def init() -> None:
    """Apply the schema. Idempotent -- every statement is IF NOT EXISTS."""
    with connect() as conn:
        conn.execute(SCHEMA.read_text())
        conn.commit()


# --------------------------------------------------------------------------
# writes
# --------------------------------------------------------------------------

def start_run(conn, task: str, model: str, isolated: bool, cwd: str) -> int:
    """Insert the run row before the subprocess starts, so a crash still leaves a trace."""
    row = conn.execute(
        """INSERT INTO runs (task, model, isolated, cwd)
           VALUES (%s, %s, %s, %s) RETURNING id""",
        (task, model, isolated, cwd),
    ).fetchone()
    conn.commit()
    return row["id"]


def save_event(conn, run_id: int, seq: int, ev: dict) -> None:
    conn.execute(
        """INSERT INTO events (run_id, seq, type, payload)
           VALUES (%s, %s, %s, %s)""",
        (run_id, seq, ev.get("type", "unknown"), Jsonb(ev)),
    )
    conn.commit()


def attach_session(conn, run_id: int, ev: dict) -> None:
    """Claude Code's session id only exists once it has started up."""
    conn.execute("UPDATE runs SET session_id = %s WHERE id = %s",
                 (ev.get("session_id"), run_id))
    conn.commit()


def finish_run(conn, run_id: int, ev: dict) -> None:
    u = ev.get("usage", {}) or {}
    conn.execute(
        """UPDATE runs SET
               status      = %s,
               finished_at = now(),
               turns       = %s,
               duration_ms = %s,
               cost_usd    = %s,
               tokens_in   = %s,
               tokens_out  = %s,
               cache_read  = %s,
               answer      = %s
           WHERE id = %s""",
        ("success" if ev.get("ok") else "error",
         ev.get("turns"), ev.get("ms"), ev.get("usd"),
         u.get("input"), u.get("output"), u.get("cache_read"),
         ev.get("answer"), run_id),
    )
    conn.commit()


def fail_run(conn, run_id: int, message: str) -> None:
    conn.execute(
        """UPDATE runs SET status = 'error', finished_at = now(), error = %s
           WHERE id = %s AND status = 'running'""",
        (message[:2000], run_id),
    )
    conn.commit()


# --------------------------------------------------------------------------
# the tee
# --------------------------------------------------------------------------

def record(events: Iterator[dict], task: str, model: str,
           isolated: bool, cwd: str) -> Iterator[dict]:
    """
    Wrap an event stream so every event lands in Postgres on its way past.

    This is a generator that consumes a generator. Callers swap

        for ev in runner.run(task, ws):
    for
        for ev in db.record(runner.run(task, ws), task, ws, ...):

    and gain durability without a single change to how they render. The first
    event yielded is a synthetic `run` event carrying the new row's id, so a
    caller can print it or build a URL from it.
    """
    with connect() as conn:
        run_id = start_run(conn, task, model, isolated, cwd)
        yield {"type": "run", "run_id": run_id}

        seq = 0
        crashed: Optional[str] = None
        try:
            for ev in events:
                save_event(conn, run_id, seq, ev)
                seq += 1

                if ev["type"] == "session":
                    attach_session(conn, run_id, ev)
                elif ev["type"] == "done":
                    finish_run(conn, run_id, ev)

                yield {**ev, "run_id": run_id, "seq": seq - 1}
        except BaseException as exc:          # includes KeyboardInterrupt
            crashed = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            # A run left 'running' is a lie. Close it out either way.
            fail_run(conn, run_id, crashed or "stream ended without a result event")


# --------------------------------------------------------------------------
# reads -- what the web UI in checkpoint 3 will call
# --------------------------------------------------------------------------

def list_runs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            """SELECT id, task, model, isolated, status, started_at,
                      turns, duration_ms, cost_usd
               FROM runs ORDER BY started_at DESC LIMIT %s""",
            (limit,),
        ).fetchall()


def get_run(run_id: int) -> Optional[dict]:
    with connect() as conn:
        return conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()


def get_events(run_id: int, after_seq: int = -1) -> list[dict]:
    """`after_seq` is how checkpoint 3 resumes a browser that reconnected."""
    with connect() as conn:
        return conn.execute(
            """SELECT seq, type, at, payload FROM events
               WHERE run_id = %s AND seq > %s ORDER BY seq""",
            (run_id, after_seq),
        ).fetchall()


def model_comparison() -> list[dict]:
    """The query that replaces re-running ab_test.py every time you wonder."""
    with connect() as conn:
        return conn.execute(
            """SELECT model,
                      isolated,
                      count(*)                       AS runs,
                      round(avg(cost_usd), 4)        AS avg_usd,
                      round(avg(duration_ms) / 1000.0, 1) AS avg_secs,
                      round(avg(turns), 1)           AS avg_turns,
                      count(*) FILTER (WHERE status = 'success') AS ok
               FROM runs
               WHERE status <> 'running'
               GROUP BY model, isolated
               ORDER BY avg_usd"""
        ).fetchall()


def tool_usage() -> list[dict]:
    """Uses the expression index -- no tool_calls table needed."""
    with connect() as conn:
        return conn.execute(
            """SELECT payload ->> 'name' AS tool, count(*) AS calls
               FROM events WHERE type = 'tool_start'
               GROUP BY 1 ORDER BY 2 DESC"""
        ).fetchall()


if __name__ == "__main__":
    init()
    print(f"schema applied to {DSN}")
