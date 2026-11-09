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
