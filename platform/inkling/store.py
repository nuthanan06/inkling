"""Where runs are kept: in Postgres, beside the events, in tables only the owner can read.

A step is saved when the model replies and again when its tools are back, so a run that's killed still has
everything it finished.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any

import asyncpg
from asyncpg.pool import PoolConnectionProxy
from pydantic import BaseModel
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.output import is_output_tool_part
from pydantic_ai.usage import RunUsage

from inkling.models import Fix, Signal
from inkling.outages import CANT_CONNECT, DatabaseUnavailable, cant_connect

_MIGRATIONS = files("inkling").joinpath("sql/migrations")
_LOCK = 7_405_001
"""An advisory lock, so two processes that start at once don't both migrate."""


@asynccontextmanager
async def open_store(url: str) -> AsyncIterator[Store]:
    """The store at `url` (DATABASE_URL), its tables made or brought up to date. Needs a user that may
    create tables. Raises DatabaseUnavailable, saying why, if it can't be opened."""
    try:
        pool = await asyncpg.create_pool(url, min_size=1, max_size=3, init=_json)
    except CANT_CONNECT as error:
        raise DatabaseUnavailable(cant_connect("DATABASE_URL", error)) from error
    try:
        try:
            async with pool.acquire() as conn:
                await _migrate(conn)
        except asyncpg.PostgresError as error:
            raise DatabaseUnavailable(f"Couldn't make the tables runs are saved in: {error}") from error
        try:
            yield Store(pool)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, ConnectionError) as error:
            raise DatabaseUnavailable(f"The database failed: {type(error).__name__}: {error}") from error
    finally:
        await pool.close()


async def _json(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


async def _migrate(conn: PoolConnectionProxy) -> None:
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS platform_migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        applied = {row["name"] for row in await conn.fetch("SELECT name FROM platform_migrations")}
        for file in sorted(_MIGRATIONS.iterdir(), key=lambda file: file.name):
            if file.name.endswith(".sql") and file.name not in applied:
                await conn.execute(file.read_text())
                await conn.execute("INSERT INTO platform_migrations (name) VALUES ($1)", file.name)


class Store:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def start_run(
        self,
        *,
        app: str,
        model: str,
        question: str,
        signal: Signal | None,
        signal_id: int | None = None,
        kind: str | None = None,
    ) -> RunRecord:
        """A new run, saved as running. Pass it to harness.run, which fills it in."""
        run_id = await self.pool.fetchval(
            "INSERT INTO runs (kind, app, model, question, signal, signal_id)"
            " VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            kind or ("ask" if signal is None else "investigate"),
            app,
            model,
            clean(question),
            clean(signal.model_dump()) if signal is not None else None,
            signal_id,
        )
        return RunRecord(self.pool, run_id)

    async def runs(self, limit: int = 20) -> Sequence[asyncpg.Record]:
        """The newest runs, each with how many steps it took."""
        rows: Sequence[asyncpg.Record] = await self.pool.fetch(
            "SELECT runs.*, (SELECT count(*) FROM steps WHERE run_id = runs.id) AS steps "
            "FROM runs ORDER BY id DESC LIMIT $1",
            limit,
        )
        return rows

    async def run(self, run_id: int) -> tuple[asyncpg.Record, Sequence[asyncpg.Record]] | None:
        """A run and its steps, or None if there's no such run."""
        run = await self.pool.fetchrow("SELECT * FROM runs WHERE id = $1", run_id)
        if run is None:
            return None
        return run, await self.pool.fetch("SELECT * FROM steps WHERE run_id = $1 ORDER BY number", run_id)


class RunRecord:
    """One run, being saved. The harness calls these as it goes.

    Any of them raises DatabaseUnavailable if the database fails: a run nobody can look back at isn't
    worth paying for, so it stops.
    """

    def __init__(self, pool: asyncpg.Pool, run_id: int) -> None:
        self.id = run_id
        self._pool = pool
        self._number = 0
        self._calls: list[dict[str, Any]] = []
        self._before = RunUsage()

    @property
    def steps(self) -> int:
        """How many replies the model has given, each of them paid for."""
        return self._number

    async def replied(self, response: ModelResponse, usage: RunUsage) -> None:
        """The model replied: a new step, before its tools run. `usage` is the run's, this reply included."""
        self._number += 1
        self._calls = [
            {
                "id": part.tool_call_id,
                "tool": part.tool_name,
                "args": _arguments(part),
                "answer": is_output_tool_part(part),
                "outcome": None,
                "result": None,
            }
            for part in response.parts
            if isinstance(part, ToolCallPart)
        ]
        before, self._before = self._before, _copy(usage)
        cost = None if usage.cost is None else usage.cost - (before.cost or 0)
        async with self._saving() as conn:
            await conn.execute(
                "INSERT INTO steps (run_id, number, thinking, said, calls, input_tokens, cached_tokens,"
                " output_tokens, cost) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                self.id,
                self._number,
                _text(response, ThinkingPart),
                _text(response, TextPart),
                clean(self._calls),
                usage.input_tokens - before.input_tokens,
                usage.cache_read_tokens - before.cache_read_tokens,
                usage.output_tokens - before.output_tokens,
                cost,
            )
            await conn.execute(
                "UPDATE runs SET input_tokens = $2, cached_tokens = $3, output_tokens = $4, cost = $5,"
                " updated_at = now() WHERE id = $1",
                self.id,
                usage.input_tokens,
                usage.cache_read_tokens,
                usage.output_tokens,
                usage.cost,
            )

    async def came_back(self, request: ModelRequest) -> None:
        """The step's tools are back: what each returned, or why a finding was rejected."""
        if not self._number:
            return  # the question itself
        by_id = {call["id"]: call for call in self._calls}
        for part in request.parts:
            outcome: str
            if isinstance(part, ToolReturnPart):
                outcome = "returned" if part.outcome == "success" else part.outcome
                call_id, result = part.tool_call_id, result_text(part)
            elif isinstance(part, RetryPromptPart):
                outcome, call_id, result = "retried", part.tool_call_id, part.model_response()
            elif isinstance(part, RetryFeedbackPart):
                outcome, call_id, result = "retried", "", str(part.content)
            else:
                continue
            call = by_id.get(call_id)
            if call is None:  # the reply itself was sent back, such as an empty one
                call = {"id": call_id, "tool": None, "args": None, "answer": True}
                self._calls.append(call)
            if call["answer"] and outcome != "returned":
                outcome = "rejected"
            call.update(outcome=outcome, result=result)
        await self._save_calls()

    async def finished(self, output: Any) -> None:
        for call in self._calls:
            if call["answer"] and call["outcome"] is None:
                call["outcome"] = "accepted"
        await self._save_calls()
        is_text = isinstance(output, str)
        saved = clean(output.model_dump(mode="json") if isinstance(output, BaseModel) else output)
        is_fix = isinstance(output, Fix)
        async with self._saving() as conn:
            await conn.execute(
                "UPDATE runs SET status = 'finished', answer = $2, finding = $3, fix = $4,"
                " updated_at = now(), ended_at = now() WHERE id = $1",
                self.id,
                clean(output) if is_text else None,
                None if is_text or is_fix else saved,
                saved if is_fix else None,
            )

    async def ended(self, status: str, reason: str, *, rejected: str | None = None) -> None:
        """The run ended without an answer. `rejected` is why its last finding was, if that ended it."""
        if rejected is not None:
            for call in self._calls:
                if call["answer"] and call["outcome"] is None:
                    call.update(outcome="rejected", result=rejected)
            await self._save_calls()
        async with self._saving() as conn:
            await conn.execute(
                "UPDATE runs SET status = $2, reason = $3, updated_at = now(), ended_at = now()"
                " WHERE id = $1",
                self.id,
                status,
                clean(reason),
            )

    async def _save_calls(self) -> None:
        async with self._saving() as conn:
            await conn.execute(
                "UPDATE steps SET calls = $3, done_at = now() WHERE run_id = $1 AND number = $2",
                self.id,
                self._number,
                clean(self._calls),
            )
            await conn.execute("UPDATE runs SET updated_at = now() WHERE id = $1", self.id)

    @asynccontextmanager
    async def _saving(self) -> AsyncIterator[PoolConnectionProxy]:
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                yield conn
        except CANT_CONNECT as error:
            why = f"{type(error).__name__}: {error}"
            raise DatabaseUnavailable(f"couldn't save run {self.id}: {why}") from error


def _arguments(call: ToolCallPart) -> Any:
    """A call's arguments as JSON, or as the text the model sent if it isn't valid JSON."""
    try:
        return call.args_as_dict(raise_if_invalid=True)
    except (ValueError, AssertionError):
        return call.args


def _text(response: ModelResponse, kind: type[ThinkingPart] | type[TextPart]) -> str | None:
    said = "\n\n".join(p.content.strip() for p in response.parts if isinstance(p, kind) and p.content.strip())
    return clean(said) or None


def _copy(usage: RunUsage) -> RunUsage:
    return RunUsage(
        input_tokens=usage.input_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        output_tokens=usage.output_tokens,
        cost=usage.cost,
    )


def clean(value: Any) -> Any:
    """Without what Postgres can't store: NUL characters, halves of surrogate pairs, and NaN in JSON."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {clean(key): clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [clean(item) for item in value]
    return value


def result_text(part: ToolReturnPart) -> str:
    """What a tool sent back, as text. Validation errors, such as a finding that doesn't fit, come back
    as a list of errors that each repeat the whole input; only where each is and what's wrong is shown."""
    if isinstance(part.content, str):
        return part.content
    if isinstance(part.content, list) and all(isinstance(e, dict) and "msg" in e for e in part.content):
        return errors_text(part.content)
    return part.model_response_str()


def errors_text(errors: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(f"{'.'.join(map(str, e.get('loc') or ())) or 'the finding'}: {e['msg']}" for e in errors)
