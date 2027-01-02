-- The coding agent: its runs, the fixes they end with, and where an approved signal is on the way to one.
ALTER TABLE runs DROP CONSTRAINT runs_kind_check;
ALTER TABLE runs ADD CONSTRAINT runs_kind_check CHECK (kind IN ('ask', 'investigate', 'fix'));
ALTER TABLE runs ADD COLUMN fix jsonb;

-- approved -> fixing -> fixed, or fix_failed.
ALTER TABLE signals DROP CONSTRAINT signals_status_check;
ALTER TABLE signals ADD CONSTRAINT signals_status_check
    CHECK (status IN ('pending', 'running', 'needs_approval', 'approved', 'rejected', 'closed', 'failed',
                      'fixing', 'fixed', 'fix_failed'));

-- Only fixes that held: the app's tests passed with them.
CREATE TABLE fixes (
    run_id      bigint      PRIMARY KEY REFERENCES runs ON DELETE CASCADE,
    signal_id   bigint      NOT NULL REFERENCES signals,
    base_commit text        NOT NULL,   -- what the diff applies to
    diff        text        NOT NULL,
    test_output text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX fixes_by_signal ON fixes (signal_id);
