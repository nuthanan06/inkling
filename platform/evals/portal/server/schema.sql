CREATE TABLE IF NOT EXISTS staff (
    id     TEXT PRIMARY KEY,
    email  TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS delegations (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS committees (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS characters (
    id           TEXT PRIMARY KEY,
    committee_id TEXT NOT NULL REFERENCES committees (id),
    name         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delegates (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL,
    school        TEXT,
    delegation_id TEXT REFERENCES delegations (id),
    committee_id  TEXT REFERENCES committees (id),
    status        TEXT NOT NULL DEFAULT 'registered',
    fee           INTEGER NOT NULL DEFAULT 0,
    aid           INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY,
    delegate_id TEXT NOT NULL REFERENCES delegates (id),
    status      TEXT NOT NULL,
    amount      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    delegate_id  TEXT PRIMARY KEY REFERENCES delegates (id),
    committee_id TEXT NOT NULL REFERENCES committees (id),
    character_id TEXT NOT NULL REFERENCES characters (id)
);

CREATE VIEW IF NOT EXISTS assignments_view AS
SELECT a.delegate_id, d.name AS delegate_name, c.name AS committee, ch.name AS character
FROM assignments a
JOIN delegates d ON d.id = a.delegate_id
JOIN committees c ON c.id = a.committee_id
JOIN characters ch ON ch.id = a.character_id
ORDER BY d.name;

CREATE VIEW IF NOT EXISTS delegates_export_view AS
SELECT id, name, school, delegation_id, status FROM delegates ORDER BY name;

CREATE VIEW IF NOT EXISTS delegations_export_view AS
SELECT g.id, g.name, count(d.id) AS delegate_count
FROM delegations g
LEFT JOIN delegates d ON d.delegation_id = g.id
GROUP BY g.id
ORDER BY g.name;

CREATE VIEW IF NOT EXISTS financial_export_view AS
SELECT d.id AS delegate_id, d.name, d.fee, d.aid,
       coalesce((SELECT sum(amount) FROM payments WHERE delegate_id = d.id AND status = 'paid'), 0) AS paid
FROM delegates d
ORDER BY d.name;
