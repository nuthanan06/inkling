"""query_events against a real database (TEST_DATABASE_URL), as the analyst role."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from urllib.parse import urlsplit

import asyncpg
import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from inkling.access import setup_analyst
from inkling.analyst import build_analyst
from inkling.tools import AnalystDeps, DatabaseUnavailable, QueryLimits, format_rows, run_query
from tests.conftest import Database

pytestmark = pytest.mark.anyio
LIMITS = QueryLimits()


async def _insert(conn: asyncpg.Connection, app: str, name: str, **properties: object) -> None:
    now = datetime(2026, 12, 28, 19, 30, tzinfo=UTC)
    await conn.execute(
        """
        INSERT INTO events (app, event_id, name, source, user_id, session_id, target_type, target_id,
                            page, "timestamp", sent_at, received_at, occurred_at, schema_version,
                            context, properties)
        VALUES ($1, $2, $3, 'server', 'sec_01', NULL, NULL, NULL, NULL, $4, $4, $4, $4, 1,
                '{"sdk_version": "1.0.0"}', $5)
        """,
        app,
        uuid.uuid4(),
        name,
        now,
        json.dumps(properties),
    )


@pytest.fixture
async def events(database: Database) -> AsyncIterator[None]:
    """Three ssicsim events and one from another app, which ssicsim's analyst must never see."""
    conn = await asyncpg.connect(database.admin_url)
    await conn.execute("TRUNCATE events")
    await _insert(conn, "ssicsim", "csv_exported", export_type="delegates", row_count=241)
    await _insert(conn, "ssicsim", "csv_exported", export_type="financial", row_count=241)
    await _insert(conn, "ssicsim", "login_succeeded", method="google")
    await _insert(conn, "other", "secret_viewed", note="another app's data")
    yield
    await conn.execute("TRUNCATE events")
    await conn.close()


async def test_the_analyst_sees_only_its_own_apps_events(events: None, analyst_db: asyncpg.Pool) -> None:
    result = await run_query(
        analyst_db, "SELECT name, count(*) FROM analyst_events GROUP BY 1 ORDER BY 1", LIMITS
    )

    assert result == "2 rows.\nname | count\ncsv_exported | 2\nlogin_succeeded | 1"


async def test_another_apps_analyst_sees_only_that_app(events: None, database: Database) -> None:
    pool = await asyncpg.create_pool(database.other_url, min_size=1, max_size=1)
    try:
        result = await run_query(pool, "SELECT name FROM analyst_events", LIMITS)
    finally:
        await pool.close()

    assert result == "1 row.\nname\nsecret_viewed"


async def test_properties_come_back_as_json(events: None, analyst_db: asyncpg.Pool) -> None:
    sql = (
        "SELECT properties->>'export_type' AS type, properties FROM analyst_events"
        " WHERE name = 'csv_exported' ORDER BY 1"
    )

    result = await run_query(analyst_db, sql, LIMITS)

    assert result.splitlines()[2] == 'delegates | {"row_count": 241, "export_type": "delegates"}'


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("SELECT * FROM events", asyncpg.InsufficientPrivilegeError),
        ("SELECT * FROM analyst_access", asyncpg.InsufficientPrivilegeError),
        ("SET ROLE postgres", asyncpg.InsufficientPrivilegeError),
        ("DELETE FROM analyst_events", asyncpg.PostgresError),
        ("CREATE TABLE notes (body text)", asyncpg.ReadOnlySQLTransactionError),
        ("SELECT 1; SELECT 2", asyncpg.PostgresSyntaxError),
    ],
    ids=["events-table", "access-list", "other-role", "delete", "create", "two-statements"],
)
async def test_anything_but_one_read_of_the_view_is_refused(
    events: None, analyst_db: asyncpg.Pool, sql: str, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await run_query(analyst_db, sql, LIMITS)


async def test_a_refused_statement_changes_nothing(events: None, analyst_db: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.PostgresError):
        await run_query(analyst_db, "DELETE FROM analyst_events", LIMITS)

    assert await run_query(analyst_db, "SELECT count(*) FROM analyst_events", LIMITS) == "1 row.\ncount\n3"


async def test_a_slow_query_is_stopped(analyst_db: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.QueryCanceledError):
        await run_query(analyst_db, "SELECT pg_sleep(5)", QueryLimits(timeout_ms=200))


async def test_rows_past_the_limit_are_left_out_and_the_model_is_told(analyst_db: asyncpg.Pool) -> None:
    result = await run_query(analyst_db, "SELECT n FROM generate_series(1, 12) AS n", QueryLimits(rows=10))

    lines = result.splitlines()
    assert lines[0] == "The first 10 rows; there are more. Count, group or add a LIMIT to see the rest."
    assert lines[1:] == ["n", *[str(n) for n in range(1, 11)]]


async def test_setting_up_again_is_safe(database: Database) -> None:
    conn = await asyncpg.connect(database.admin_url)
    try:
        role = urlsplit(database.analyst_url).username or ""
        await setup_analyst(conn, app="ssicsim", role=role)
        assert await conn.fetchval("SELECT app FROM analyst_access WHERE role = $1", role) == "ssicsim"
    finally:
        await conn.close()


async def test_setup_leaves_a_role_it_didnt_make_alone(database: Database) -> None:
    role = f"{urlsplit(database.analyst_url).username}_collector"
    conn = await asyncpg.connect(database.admin_url)
    try:
        await conn.execute(f'CREATE ROLE "{role}" LOGIN')
        with pytest.raises(ValueError, match="already exists"):
            await setup_analyst(conn, app="ssicsim", role=role)

        assert await conn.fetchval("SELECT rolconfig FROM pg_roles WHERE rolname = $1", role) is None
        assert not await conn.fetchval("SELECT true FROM analyst_access WHERE role = $1", role)
        assert not await conn.fetchval("SELECT has_table_privilege($1, 'analyst_events', 'SELECT')", role)
    finally:
        await conn.execute(f'DROP OWNED BY "{role}"')
        await conn.execute(f'DROP ROLE "{role}"')
        await conn.close()


@pytest.mark.parametrize(
    ("app", "role"),
    [("ssicsim", 'x"; DROP TABLE events; --'), ("ssicsim", "1role"), ("Bad App", "analyst")],
)
async def test_setup_refuses_names_that_arent_plain(database: Database, app: str, role: str) -> None:
    conn = await asyncpg.connect(database.admin_url)
    try:
        with pytest.raises(ValueError):
            await setup_analyst(conn, app=app, role=role)
    finally:
        await conn.close()


def test_values_are_shown_plainly_and_kept_short() -> None:
    limits = QueryLimits(cell_chars=12)
    rows = [(None, True, 3.5, "a | b\nc", "x" * 20, datetime(2026, 12, 28, tzinfo=UTC))]

    result = format_rows(["a", "b", "c", "d", "e", "f"], rows, limits)

    assert result.splitlines()[2] == "null | true | 3.5 | a \\| b\\nc | xxxxxxxxxxx… | 2026-12-28T…"


def test_a_statement_with_no_columns_says_so() -> None:
    assert format_rows([], [], LIMITS) == "The statement ran. It returns no columns."


async def _first_reply_to(pool: asyncpg.Pool, sql: str, limits: QueryLimits = LIMITS) -> ToolReturnPart:
    """Run the analyst with a model that sends `sql` once, and return what came back to the model."""

    def send_once(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("query_events", {"sql": sql})])
        return ModelResponse(parts=[TextPart("done")])

    result = await build_analyst("", FunctionModel(send_once)).run(
        "?", deps=AnalystDeps(db=pool, limits=limits)
    )
    [reply] = [
        part
        for message in result.all_messages()
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
    return reply


@pytest.mark.parametrize(
    ("sql", "told"),
    [
        ("SELECT nope FROM analyst_events", 'Postgres refused the query: column "nope" does not exist'),
        ("SELEKT 1", 'Postgres refused the query: syntax error at or near "SELEKT"'),
        ("SELECT 'many'::int", 'Postgres refused the query: invalid input syntax for type integer: "many"'),
        (
            "SELECT * FROM events",
            "Postgres refused the query: permission denied for table events "
            "Only the view analyst_events can be read.",
        ),
        ("CREATE TABLE notes (body text)", "Only reads are allowed."),
        ("SELECT 1; SELECT 2", "Send one statement per call."),
    ],
    ids=["unknown-column", "syntax", "bad-cast", "no-access", "write", "two-statements"],
)
async def test_a_query_the_model_can_fix_goes_back_to_it(
    analyst_db: asyncpg.Pool, sql: str, told: str
) -> None:
    reply = await _first_reply_to(analyst_db, sql)

    assert reply.outcome == "retried"
    assert told in str(reply.content)


async def test_a_slow_query_goes_back_to_the_model_with_how_to_narrow_it(analyst_db: asyncpg.Pool) -> None:
    reply = await _first_reply_to(analyst_db, "SELECT pg_sleep(5)", QueryLimits(timeout_ms=200))

    assert reply.outcome == "retried"
    assert str(reply.content).startswith("The query ran for more than 0.2 seconds and was stopped.")


async def test_the_model_fixes_its_query_and_answers(events: None, analyst_db: asyncpg.Pool) -> None:
    def fix_then_answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        last = messages[-1]
        assert isinstance(last, ModelRequest)
        returned = [part for part in last.parts if isinstance(part, ToolReturnPart)]
        if not returned:
            return ModelResponse(parts=[ToolCallPart("query_events", {"sql": "SELECT count(*) FROM evnts"})])
        if returned[0].outcome == "retried":
            return ModelResponse(
                parts=[ToolCallPart("query_events", {"sql": "SELECT count(*) FROM analyst_events"})]
            )
        return ModelResponse(parts=[TextPart(str(returned[0].content))])

    result = await build_analyst("", FunctionModel(fix_then_answer)).run("?", deps=AnalystDeps(db=analyst_db))

    assert result.output == "1 row.\ncount\n3"


async def test_a_database_that_cant_be_used_stops_the_run(database: Database) -> None:
    pool = await asyncpg.create_pool(database.analyst_url, min_size=1, max_size=1)
    await pool.close()  # every acquire now fails, as when the database goes away

    with pytest.raises(DatabaseUnavailable, match="InterfaceError"):
        await _first_reply_to(pool, "SELECT 1")
