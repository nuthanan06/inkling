-- A fix goes on to a draft pull request: fixed -> opening_pr -> pr_open, or pr_failed.
ALTER TABLE signals DROP CONSTRAINT signals_status_check;
ALTER TABLE signals ADD CONSTRAINT signals_status_check
    CHECK (status IN ('pending', 'running', 'needs_approval', 'approved', 'rejected', 'closed', 'failed',
                      'fixing', 'fixed', 'fix_failed', 'opening_pr', 'pr_open', 'pr_failed'));
ALTER TABLE signals ADD COLUMN pr_url text;
