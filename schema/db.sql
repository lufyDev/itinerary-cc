-- itinerary-cc, checkpoint 2.
--
-- Two tables. `runs` is one row per agent invocation -- the summary you query
-- when you want to compare models or add up a week's spend. `events` is the
-- full trace, one row per event, in order.
--
-- Deliberately NOT normalised past this point: no `tools` table, no
-- `tool_calls` table. The event payload is JSONB, so a question we have not
-- thought of yet is still answerable from data we already captured. Reach for
-- a real column only once a query gets written often enough to hurt.

CREATE TABLE IF NOT EXISTS runs (
    id          BIGSERIAL   PRIMARY KEY,
    task        TEXT        NOT NULL,
    model       TEXT        NOT NULL,
    isolated    BOOLEAN     NOT NULL,
    cwd         TEXT,
    session_id  TEXT,                 -- Claude Code's own id, arrives in system/init
    status      TEXT        NOT NULL DEFAULT 'running',   -- running | success | error
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    turns       INT,
    duration_ms INT,
    cost_usd    NUMERIC(10, 6),
    tokens_in   INT,
    tokens_out  INT,
    cache_read  INT,
    answer      TEXT,                 -- the agent's final message
    error       TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id      BIGSERIAL   PRIMARY KEY,
    run_id  BIGINT      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq     INT         NOT NULL,     -- ordering within the run; stdout order
    type    TEXT        NOT NULL,     -- our vocabulary: session|text|thinking|tool_start|...
    at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload JSONB       NOT NULL,     -- the normalised event, `raw` included
    UNIQUE (run_id, seq)
);

-- The two access patterns we actually have:
--   "replay run 7 in order"      -> (run_id, seq)
--   "show me the last 20 runs"   -> started_at DESC
CREATE INDEX IF NOT EXISTS events_run_seq_idx  ON events (run_id, seq);
CREATE INDEX IF NOT EXISTS runs_started_idx    ON runs (started_at DESC);

-- Lets us ask "which tool ran most often" without a tool_calls table.
CREATE INDEX IF NOT EXISTS events_tool_name_idx
    ON events ((payload ->> 'name')) WHERE type = 'tool_start';

-- ------------------------------------------------------------------------
-- LISTEN/NOTIFY: how a browser finds out about a row it did not insert.
--
-- The alternative is polling ("SELECT ... WHERE seq > $1" every 500ms), which
-- works but burns a query per client per tick. NOTIFY pushes instead.
--
-- The payload is ONLY the run id, never the event. pg_notify caps payloads at
-- 8000 bytes, and an event with a tool result in it blows past that -- so the
-- notification is a doorbell, and the listener does a SELECT to see who it is.
-- That is also what makes it correct: the SELECT is `seq > last_seen`, so a
-- client that missed a notification (or connected late) still catches up.
-- ------------------------------------------------------------------------

-- One function serving two tables, branching on TG_TABLE_NAME. Note that
-- `COALESCE(NEW.run_id, NEW.id)` does NOT work here: plpgsql resolves the field
-- reference itself, so a field the record type does not have is an error, not a
-- NULL that COALESCE can absorb.
CREATE OR REPLACE FUNCTION notify_run_change() RETURNS trigger AS $$
BEGIN
    IF TG_TABLE_NAME = 'events' THEN
        PERFORM pg_notify('run_changed', NEW.run_id::text);
    ELSE
        PERFORM pg_notify('run_changed', NEW.id::text);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS events_notify ON events;
CREATE TRIGGER events_notify AFTER INSERT ON events
    FOR EACH ROW EXECUTE FUNCTION notify_run_change();

-- Also fires when a run finishes, so the UI can swap "running" for the summary.
DROP TRIGGER IF EXISTS runs_notify ON runs;
CREATE TRIGGER runs_notify AFTER UPDATE ON runs
    FOR EACH ROW EXECUTE FUNCTION notify_run_change();
