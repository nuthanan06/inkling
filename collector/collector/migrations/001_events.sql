-- One row per accepted event. The columns are the v1 envelope (web-analytics-sdk/schema/event.schema.json);
-- context and properties stay as sent, in jsonb.
CREATE TABLE events (
    app            text        NOT NULL,  -- from the write key, not the event
    event_id       uuid        NOT NULL,
    name           text        NOT NULL,
    source         text        NOT NULL CHECK (source IN ('client', 'server')),
    user_id        text,
    session_id     uuid,
    target_type    text,
    target_id      text,
    page           text,
    "timestamp"    timestamptz NOT NULL,  -- the sender's clock
    sent_at        timestamptz NOT NULL,  -- the sender's clock, when the batch left
    received_at    timestamptz NOT NULL,  -- the collector's clock
    -- When it happened, by the collector's clock: received_at - (sent_at - timestamp), so a
    -- sender whose clock is off still lands at the right time.
    occurred_at    timestamptz NOT NULL,
    schema_version integer     NOT NULL,
    context        jsonb       NOT NULL,
    properties     jsonb       NOT NULL,
    -- Duplicates are caught here, so any number of collectors can write at once.
    PRIMARY KEY (app, event_id)
);

-- The platform reads by app over a time range, often for one event name.
CREATE INDEX events_app_occurred_at ON events (app, occurred_at);
CREATE INDEX events_app_name_occurred_at ON events (app, name, occurred_at);
