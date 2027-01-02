-- What a worker needs to claim a signal, and to notice that another worker died holding one.
ALTER TABLE signals
    ADD COLUMN claim        uuid,               -- the worker's, while running
    ADD COLUMN heartbeat_at timestamptz,        -- when that worker last said it's alive
    ADD COLUMN attempts     integer NOT NULL DEFAULT 0;
