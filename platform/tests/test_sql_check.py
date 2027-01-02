"""The check on the model's SQL before it runs. The database's own limits are tested in test_tools.py."""

from __future__ import annotations

import asyncpg
import pytest

from evals.cases import CASES
from inkling.sql_check import QueryRefused, check_sql
from inkling.tools import QueryLimits, fetch_rows


@pytest.mark.parametrize(
    "sql",
    [
        *[case.signal.sql for case in CASES],
        "select * from ANALYST_EVENTS;",
        "SELECT * FROM public.analyst_events",
        "SELECT name FROM analyst_events UNION ALL SELECT page FROM analyst_events",
        "WITH e AS (SELECT * FROM analyst_events), f AS (SELECT * FROM e) SELECT * FROM f, e",
        "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 5) SELECT * FROM n",
        "SELECT (WITH e AS (SELECT 1 AS i) SELECT i FROM e) FROM analyst_events",
        "SELECT d FROM generate_series('2026-12-01'::date, '2026-12-29', '1 day') AS d",
        "SELECT p.key, pg_typeof(p.value) FROM analyst_events, jsonb_each(properties) AS p",
        "SELECT name, count(*) FILTER (WHERE properties ? 'status'), lag(name) OVER (ORDER BY name) "
        "FROM analyst_events GROUP BY name",
        "SELECT 'DELETE FROM events; DROP TABLE events' AS note -- from events",
    ],
)
def test_reads_of_the_view_are_let_through(sql: str) -> None:
    check_sql(sql)


@pytest.mark.parametrize(
    ("sql", "said"),
    [
        ("SELECT * FROM events", "The query also names events."),
        ("SELECT * FROM analyst_events, (SELECT * FROM pg_roles) AS r", "The query also names pg_roles"),
        ("SELECT (SELECT max(app) FROM analyst_access) FROM analyst_events", "names analyst_access"),
        ("SELECT * FROM other.analyst_events", "names other.analyst_events"),
        ('SELECT * FROM "ANALYST_EVENTS"', 'names "ANALYST_EVENTS"'),
        ("TABLE events", "names events"),
        # The inner events is the real table, not the CTE of the same name.
        ("WITH events AS (SELECT * FROM events) SELECT * FROM events", "names events"),
        ("SELECT * FROM events, (WITH events AS (SELECT 1) SELECT * FROM events) AS e", "names events"),
        ("WITH a AS (SELECT * FROM b), b AS (SELECT 1) SELECT * FROM a", "names b"),
        ("SELECT 1; SELECT 2", "one statement"),
        ("", "one statement"),
        ("DELETE FROM analyst_events", "Only reads"),
        ("WITH d AS (DELETE FROM analyst_events RETURNING *) SELECT * FROM d", "Only reads"),
        ("SELECT * INTO copy FROM analyst_events", "Only reads"),
        ("SELECT * FROM analyst_events FOR UPDATE", "Only reads"),
        ("COPY analyst_events TO '/tmp/events'", "Only reads"),
        ("SET ROLE postgres", "Only reads"),
        ("SELECT pg_sleep(60)", "pg_sleep isn't allowed"),
        ("SELECT pg_catalog.pg_read_file('/etc/passwd')", "pg_read_file isn't allowed"),
        ("SELECT * FROM pg_ls_dir('.')", "pg_ls_dir isn't allowed"),
        ("SELECT query_to_xml('SELECT * FROM events', true, true, '')", "query_to_xml isn't allowed"),
        ("SELECT * FROM ts_stat('SELECT to_tsvector(name) FROM events')", "ts_stat isn't allowed"),
        ("SELECT ts_rewrite('a'::tsquery, 'SELECT 1')", "ts_rewrite isn't allowed"),
        ("SELECT set_config('statement_timeout', '0', false)", "set_config isn't allowed"),
        ("SELECT count( FROM analyst_events", "couldn't be read"),
        ("SELEKT 1", "couldn't be read"),
    ],
)
def test_anything_else_is_refused(sql: str, said: str) -> None:
    with pytest.raises(QueryRefused) as refused:
        check_sql(sql)

    assert said in str(refused.value)


@pytest.mark.anyio
async def test_the_inner_name_in_a_with_really_is_the_table(analyst_db: asyncpg.Pool) -> None:
    # What the check above assumes about Postgres.
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="table events"):
        await fetch_rows(
            analyst_db, "WITH events AS (SELECT * FROM events) SELECT * FROM events", QueryLimits()
        )
