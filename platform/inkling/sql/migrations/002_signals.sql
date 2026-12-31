-- Signals waiting to be investigated, and what became of each. Analyst roles aren't granted this table.
CREATE TABLE signals (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app        text        NOT NULL,
    summary    text        NOT NULL,
    sql        text        NOT NULL,
    -- pending -> running -> needs_approval -> approved or rejected, by a person. A finding that isn't
    -- a real problem (not_real, missing_data) has nothing to approve: closed. Without a finding: failed.
    status     text        NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'running', 'needs_approval', 'approved',
                                             'rejected', 'closed', 'failed')),
    finding    jsonb,
    reason     text,                  -- why a person rejected the finding, or why there is none
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz            -- when a person approved or rejected it
);

CREATE INDEX signals_by_status ON signals (status, id);

-- The signal a run investigated. Null for a question, or a signal handed straight to `investigate`.
ALTER TABLE runs ADD COLUMN signal_id bigint REFERENCES signals;
CREATE INDEX runs_by_signal ON runs (signal_id);
