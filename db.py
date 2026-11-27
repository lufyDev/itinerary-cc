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
import time
from pathlib import Path
from typing import Iterator, Optional

import psycopg
from psycopg.types.json import Jsonb

# `postgresql:///itinerary_cc` means "local socket, current OS user, that db".
# Where the database is, in order of preference:
#   ITINERARY_CC_DSN   ours, wins over everything -- used to point a local run
#                      at a scratch database without touching anything else
#   DATABASE_URL       what every managed host injects (Railway, Render, Heroku,
#                      Fly). Supporting it is the difference between deploying
#                      and editing config in a dashboard.
#   the local default  a Postgres on this machine
DSN = (os.environ.get("ITINERARY_CC_DSN")
       or os.environ.get("DATABASE_URL")
       or "postgresql:///itinerary_cc")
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


def accumulate_result(conn, run_id: int, ev: dict) -> None:
    """
    Fold one `result` event into the run row. **A run can emit several.**

    This surprised me. The `Agent` tool is asynchronous: the parent delegates,
    ends its turn, and Claude Code emits a `result`. When the subagent reports,
    the parent wakes and runs again -- another `result`. Run 14 produced three
    (7, 5 and 1 turns) for a single run.

    So these are segments of one run, not separate runs:
      - turns and duration and tokens ADD UP across them
      - cost is the session total, reported again each time, so take the latest
      - the answer is whatever the final segment said

    Crucially this does NOT set `status` or `finished_at`. Marking the run
    finished at the first `result` would be wrong twice over: the summary would
    describe one segment instead of the run, and `follow()` stops tailing when
    status leaves 'running' -- so every browser would disconnect mid-run while
    the agent was still working. The run is closed in `close_run`, once the
    process has actually exited.
    """
    u = ev.get("usage", {}) or {}
    conn.execute(
        """UPDATE runs SET
               turns       = coalesce(turns, 0)       + coalesce(%s, 0),
               duration_ms = coalesce(duration_ms, 0) + coalesce(%s, 0),
               tokens_in   = coalesce(tokens_in, 0)   + coalesce(%s, 0),
               tokens_out  = coalesce(tokens_out, 0)  + coalesce(%s, 0),
               cache_read  = coalesce(cache_read, 0)  + coalesce(%s, 0),
               cost_usd    = %s,
               answer      = %s
           WHERE id = %s""",
        (ev.get("turns"), ev.get("ms"),
         u.get("input"), u.get("output"), u.get("cache_read"),
         ev.get("usd"), ev.get("answer"), run_id),
    )
    conn.commit()


def close_run(conn, run_id: int, ok: bool, error: Optional[str]) -> None:
    """Set the final status, once -- after the subprocess has exited."""
    conn.execute(
        """UPDATE runs SET status = %s, finished_at = now(), error = %s
           WHERE id = %s AND status = 'running'""",
        ("success" if ok else "error", (error or None) and error[:2000], run_id),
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
        last_ok: Optional[bool] = None     # None = no result event ever arrived
        try:
            for ev in events:
                save_event(conn, run_id, seq, ev)
                seq += 1

                if ev["type"] == "session":
                    attach_session(conn, run_id, ev)
                elif ev["type"] == "done":
                    # One run can emit several of these -- fold, do not replace.
                    accumulate_result(conn, run_id, ev)
                    last_ok = bool(ev.get("ok"))

                yield {**ev, "run_id": run_id, "seq": seq - 1}
        except BaseException as exc:          # includes KeyboardInterrupt
            crashed = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            # A run left 'running' is a lie. Close it out either way, and only
            # here -- the subprocess has exited by now, so this is the first
            # moment we actually know how it went.
            close_run(
                conn, run_id,
                ok=(last_ok is True and crashed is None),
                error=crashed or (None if last_ok is not None
                                  else "stream ended without a result event"),
            )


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


# --------------------------------------------------------------------------
# replay, then tail -- what the browser actually consumes
# --------------------------------------------------------------------------

HEARTBEAT_SECS = 10.0

# Paced replay: the longest we will sit still on one gap. A real run has a
# 40-second WebSearch in it, and 40 seconds of nothing is indistinguishable
# from a broken page.
MAX_REPLAY_GAP_SECS = 2.5


def replay_paced(conn, run_id: int, after_seq: int, speed: float) -> Iterator[dict]:
    """
    Re-stream a *finished* run at the pace it originally happened, sped up.

    This exists for the public demo, and it is the clearest payoff of the
    checkpoint-2 decision. The event log stored `at` on every row, so a finished
    run is not a dead transcript -- it can be played back. A visitor watches the
    planner think, call a tool, delegate to the critic and get blocked by a hook,
    in the original order and the original rhythm, for no tokens and no API key.

    `speed` is a multiplier: 4.0 means four times faster than it really was. Any
    single gap is capped, because one 40-second WebSearch would otherwise look
    exactly like a hung page.
    """
    rows = _events_after(conn, run_id, after_seq)
    previous = None
    for row in rows:
        now = row.get("at")
        if previous is not None and now is not None:
            gap = (now - previous).total_seconds() / max(speed, 0.1)
            if gap > 0:
                time.sleep(min(gap, MAX_REPLAY_GAP_SECS))
        previous = now
        yield {**row["payload"], "seq": row["seq"]}


def follow(run_id: int, after_seq: int = -1,
           heartbeat: float = HEARTBEAT_SECS, pace: float = 0.0) -> Iterator[dict]:
    """
    Yield every event of a run from `after_seq` onward, then keep yielding as
    new ones arrive, until the run stops being `running`.

    This is the function that makes the web UI correct rather than merely live:

      * **replay** is a plain SELECT, so a browser that connects late -- or
        reconnects after a refresh -- sees everything it missed;
      * **tail** waits on Postgres `LISTEN`, so there is no polling;
      * the client tells us its last-seen `seq`, so replay and tail join with
        no gap and no duplicate.

    A second browser tab can follow a run it did not start. Nothing here talks
    to the subprocess -- it only reads rows, which is why that works at all.

    Yields `{"type": ...}` event payloads, plus `{"type": "_heartbeat"}` while
    idle (proxies and load balancers drop a silent connection) and a final
    `{"type": "_end", "run": {...}}` carrying the finished summary.
    """
    # autocommit: LISTEN must not sit inside a transaction, or notifications
    # only arrive when that transaction commits.
    with psycopg.connect(DSN, autocommit=True,
                         row_factory=psycopg.rows.dict_row) as conn:
        conn.execute("LISTEN run_changed")
        last = after_seq

        # Paced replay only makes sense for a run that has already finished -- a
        # live run is already arriving at its own pace. So this is decided once,
        # up front, and then we fall through to the normal path either way.
        if pace > 0:
            run = conn.execute("SELECT * FROM runs WHERE id = %s",
                               (run_id,)).fetchone()
            if run is None:
                yield {"type": "error", "message": f"no run {run_id}"}
                return
            if run["status"] != "running":
                for ev in replay_paced(conn, run_id, last, pace):
                    yield ev
                yield {"type": "_end", "run": _run_summary(run)}
                return

        while True:
            for row in _events_after(conn, run_id, last):
                last = row["seq"]
                yield {**row["payload"], "seq": row["seq"]}

            run = conn.execute("SELECT * FROM runs WHERE id = %s",
                               (run_id,)).fetchone()
            if run is None:
                yield {"type": "error", "message": f"no run {run_id}"}
                return
            if run["status"] != "running":
                # One last sweep: a row may have landed between SELECTs.
                for row in _events_after(conn, run_id, last):
                    last = row["seq"]
                    yield {**row["payload"], "seq": row["seq"]}
                yield {"type": "_end", "run": _run_summary(run)}
                return

            # Block until something changes, or until it is time to say hello.
            # The payload is just an id, so we re-SELECT either way.
            woke = False
            for _ in conn.notifies(timeout=heartbeat, stop_after=1):
                woke = True
            if not woke:
                yield {"type": "_heartbeat"}


def _events_after(conn, run_id: int, seq: int) -> list[dict]:
    return conn.execute(
        """SELECT seq, type, payload, at FROM events
           WHERE run_id = %s AND seq > %s ORDER BY seq""",
        (run_id, seq),
    ).fetchall()


def _run_summary(run: dict) -> dict:
    """JSON-safe view of a runs row, for the browser."""
    return {
        "id": run["id"],
        "task": run["task"],
        "model": run["model"],
        "isolated": run["isolated"],
        "status": run["status"],
        "started_at": run["started_at"].isoformat() if run["started_at"] else None,
        "turns": run["turns"],
        "duration_ms": run["duration_ms"],
        "cost_usd": float(run["cost_usd"]) if run["cost_usd"] is not None else None,
        "tokens_in": run["tokens_in"],
        "tokens_out": run["tokens_out"],
        "cache_read": run["cache_read"],
        "answer": run["answer"],
        "error": run["error"],
    }


def run_summary(run_id: int) -> Optional[dict]:
    run = get_run(run_id)
    return _run_summary(run) if run else None


def list_runs_json(limit: int = 30) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM runs ORDER BY started_at DESC LIMIT %s""",
            (limit,),
        ).fetchall()
    return [_run_summary(r) for r in rows]
