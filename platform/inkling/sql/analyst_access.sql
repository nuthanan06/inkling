-- The analyst reads one app's events, and the database enforces it. Each app gets a login role
-- that can read analyst_events and nothing else; the view keeps the rows whose app is the one this
-- table names for the role running the query. Run by `inkling setup-analyst`, after the
-- collector's migrations have made the events table. Safe to run again.

CREATE TABLE IF NOT EXISTS analyst_access (
    role name PRIMARY KEY,  -- a login role made for the analyst
    app  text NOT NULL      -- the one app it may read
);
REVOKE ALL ON analyst_access FROM PUBLIC;

-- current_user is the role running the query, not the view's owner, and an analyst role can't
-- switch to another. security_barrier applies this filter before anything in the caller's own
-- WHERE, so a function there never sees another app's rows. The app column is left out: it's
-- always the same.
CREATE OR REPLACE VIEW analyst_events WITH (security_barrier) AS
SELECT e.event_id, e.name, e.source, e.user_id, e.session_id, e.target_type, e.target_id, e.page,
       e.occurred_at, e."timestamp", e.sent_at, e.received_at, e.schema_version, e.context,
       e.properties
FROM events e
JOIN analyst_access a ON a.app = e.app
WHERE a.role = current_user;
