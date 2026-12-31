-- Every run of an agent, and each step it took. Saved as the run goes, so a run that's killed still has
-- every step it finished. Analyst roles aren't granted either table.
CREATE TABLE runs (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind          text        NOT NULL CHECK (kind IN ('ask', 'investigate')),
    app           text        NOT NULL,
    model         text        NOT NULL,
    question      text        NOT NULL,  -- what the model was sent, the time included
    signal        jsonb,                 -- for an investigation
    -- running: or killed, if updated_at is long ago. stopped: it gave up, such as at its step limit.
    -- failed: the database, the model's API or inkling itself did. interrupted: with Ctrl-C.
    status        text        NOT NULL DEFAULT 'running'
                              CHECK (status IN ('running', 'finished', 'stopped', 'failed', 'interrupted')),
    reason        text,                  -- why it ended without an answer
    answer        text,                  -- for a question
    finding       jsonb,                 -- for an investigation
    input_tokens  bigint      NOT NULL DEFAULT 0,  -- those read from the cache included
    cached_tokens bigint      NOT NULL DEFAULT 0,
    output_tokens bigint      NOT NULL DEFAULT 0,
    cost          numeric,               -- US dollars; null when the model's price isn't known
    started_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    ended_at      timestamptz
);

-- One reply from the model, and what its tool calls came back with.
CREATE TABLE steps (
    run_id        bigint      NOT NULL REFERENCES runs ON DELETE CASCADE,
    number        integer     NOT NULL,
    thinking      text,
    said          text,
    -- [{id, tool, args, answer, outcome, result}]. The outcome is null until the tool is done, then
    -- returned, retried or failed. For a finding (answer is true), it's accepted or rejected.
    calls         jsonb       NOT NULL DEFAULT '[]',
    input_tokens  bigint      NOT NULL,
    cached_tokens bigint      NOT NULL,
    output_tokens bigint      NOT NULL,
    cost          numeric,
    replied_at    timestamptz NOT NULL DEFAULT now(),
    done_at       timestamptz,           -- when every tool call was back
    PRIMARY KEY (run_id, number)
);
