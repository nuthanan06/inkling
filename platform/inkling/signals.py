"""Signals waiting their turn, and the person's answer to each finding.

A signal goes pending -> running -> needs_approval -> approved or rejected. A finding that there's no real
problem, or that data is missing, has nothing to approve, so its signal is closed. An approved one goes on,
approved -> fixing -> fixed -> opening_pr -> pr_open.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from inkling.coding import Patch
from inkling.models import Finding, Signal
from inkling.store import Store, clean

WAITING = ("needs_approval",)
WITH_FINDINGS = (
    *("needs_approval", "approved", "rejected", "closed"),
    *("fixing", "fixed", "fix_failed", "opening_pr", "pr_open", "pr_failed"),
)


MAX_ATTEMPTS = 3
"""Tries a signal gets. One that keeps failing halfway shouldn't be paid for forever."""

GONE_AFTER = timedelta(seconds=60)
"""A worker that hasn't been heard from for this long is taken to be dead."""


@dataclass(frozen=True)
class Stage:
    """A part of a signal's way that a worker does: the statuses it takes a signal from, and through."""

    waiting: str
    working: str
    failed: str


INVESTIGATE = Stage("pending", "running", "failed")
FIX = Stage("approved", "fixing", "fix_failed")
OPEN_PR = Stage("fixed", "opening_pr", "pr_failed")
STAGES = (INVESTIGATE, FIX, OPEN_PR)


@dataclass(frozen=True)
class Claim:
    """A signal one worker is working on. Its token stops a worker that was taken for dead from saving
    over the one that took over."""

    id: int
    token: uuid.UUID
    signal: Signal
    stage: Stage
    finding: Finding | None
    """What was approved, in the stages after that."""


class NotWaiting(Exception):
    """The signal can't be approved or rejected, and why."""


def status_for(finding: Finding) -> str:
    return "needs_approval" if finding.verdict == "real" else "closed"


async def add(store: Store, signal: Signal, *, app: str) -> int:
    """Queue a signal. Returns its id."""
    signal_id: int = await store.pool.fetchval(
        "INSERT INTO signals (app, summary, sql) VALUES ($1, $2, $3) RETURNING id",
        app,
        clean(signal.summary),
        clean(signal.sql),
    )
    return signal_id


async def newest(
    store: Store, *, statuses: Sequence[str] | None = None, limit: int = 20
) -> Sequence[asyncpg.Record]:
    rows: Sequence[asyncpg.Record] = await store.pool.fetch(
        "SELECT * FROM signals WHERE $1::text[] IS NULL OR status = ANY ($1) ORDER BY id DESC LIMIT $2",
        statuses,
        limit,
    )
    return rows


async def get(store: Store, signal_id: int) -> asyncpg.Record | None:
    """A signal, with the id of its newest run, or None if there's no such signal."""
    return await store.pool.fetchrow(
        "SELECT signals.*, (SELECT max(id) FROM runs WHERE signal_id = signals.id) AS run_id "
        "FROM signals WHERE id = $1",
        signal_id,
    )


async def approve(store: Store, signal_id: int) -> asyncpg.Record:
    return await _decide(store, signal_id, "approved", None)


async def reject(store: Store, signal_id: int, reason: str) -> asyncpg.Record:
    return await _decide(store, signal_id, "rejected", reason)


async def _decide(store: Store, signal_id: int, status: str, reason: str | None) -> asyncpg.Record:
    """Record a person's answer, once: only a signal that's waiting for one takes it."""
    decided = await store.pool.fetchrow(
        "UPDATE signals SET status = $2, reason = $3, attempts = 0, updated_at = now(), decided_at = now()"
        " WHERE id = $1 AND status = 'needs_approval' RETURNING *",
        signal_id,
        status,
        clean(reason),
    )
    if decided is not None:
        return decided
    signal = await get(store, signal_id)
    if signal is None:
        raise NotWaiting(f"There's no signal {signal_id}.")
    raise NotWaiting(f"Signal {signal_id} isn't waiting for approval: it's {signal['status']}.")


async def claim(
    store: Store, *, app: str, stage: Stage = INVESTIGATE, signal_id: int | None = None
) -> Claim | None:
    """Take the oldest signal of `app` that's waiting for `stage`, or the one named, or None when there isn't
    one. Two workers never get the same one."""
    token = uuid.uuid4()
    row = await store.pool.fetchrow(
        "UPDATE signals SET status = $4, claim = $2, heartbeat_at = now(), updated_at = now(),"
        " attempts = attempts + 1, reason = NULL"
        " WHERE id = (SELECT id FROM signals WHERE status = $3 AND app = $1"
        " AND ($5::bigint IS NULL OR id = $5) ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *",
        app,
        token,
        stage.waiting,
        stage.working,
        signal_id,
    )
    if row is None:
        return None
    finding = Finding.model_validate(row["finding"]) if stage is not INVESTIGATE else None
    return Claim(row["id"], token, Signal(summary=row["summary"], sql=row["sql"]), stage, finding)


async def beat(store: Store, claimed: Claim) -> bool:
    """Say the worker is alive. False when the signal isn't its any more."""
    return await _update(store, claimed, "heartbeat_at = now()") is not None


async def settle(store: Store, claimed: Claim, finding: Finding) -> str | None:
    """Save the finding. Returns the signal's new status, or None when the signal isn't its any more."""
    return await _update(
        store,
        claimed,
        "status = $3, finding = $4, claim = NULL, updated_at = now()",
        status_for(finding),
        clean(finding.model_dump(mode="json")),
    )


async def settle_fix(store: Store, claimed: Claim, patch: Patch, *, run_id: int) -> str | None:
    """Save a fix that held. Returns the signal's new status, or None when it isn't this worker's any more."""
    async with store.pool.acquire() as conn, conn.transaction():
        status = await _update(
            store, claimed, "status = 'fixed', attempts = 0, claim = NULL, updated_at = now()", conn=conn
        )
        if status is not None:
            await conn.execute(
                "INSERT INTO fixes (run_id, signal_id, base_commit, diff, test_output)"
                " VALUES ($1, $2, $3, $4, $5)",
                run_id,
                claimed.id,
                patch.base,
                patch.diff,
                clean(patch.test_output),
            )
    return status


async def settle_pr(store: Store, claimed: Claim, url: str) -> str | None:
    """Save the pull request's link. Returns the signal's new status, or None when it isn't this worker's any
    more."""
    return await _update(
        store, claimed, "status = 'pr_open', pr_url = $3, claim = NULL, updated_at = now()", url
    )


async def newest_fix(store: Store, signal_id: int) -> asyncpg.Record | None:
    """The signal's newest fix, with what the agent said about it, or None."""
    return await store.pool.fetchrow(
        "SELECT fixes.*, runs.fix FROM fixes JOIN runs ON runs.id = run_id WHERE fixes.signal_id = $1"
        " ORDER BY run_id DESC LIMIT 1",
        signal_id,
    )


async def fail(store: Store, claimed: Claim, reason: str) -> str | None:
    """The run ended by itself without an answer. Trying again would likely end the same way."""
    return await _update(
        store,
        claimed,
        "status = $3, reason = $4, claim = NULL, updated_at = now()",
        claimed.stage.failed,
        clean(reason),
    )


async def put_back(store: Store, claimed: Claim, reason: str, *, counts: bool) -> str | None:
    """Back to waiting after a crash or an outage, or failed when it's had its tries. With `counts` false,
    this one isn't counted as a try. Returns which, or None when the signal isn't its any more."""
    return await _update(
        store,
        claimed,
        "attempts = attempts - $3, claim = NULL, updated_at = now(), reason = $4,"
        " status = CASE WHEN attempts - $3 >= $5 THEN $6 ELSE $7 END",
        0 if counts else 1,
        clean(reason),
        MAX_ATTEMPTS,
        claimed.stage.failed,
        claimed.stage.waiting,
    )


async def put_back_abandoned(store: Store) -> Sequence[int]:
    """Put back the signals of workers that died, and mark their runs. Returns the signals' ids."""
    ids: list[int] = []
    async with store.pool.acquire() as conn, conn.transaction():
        for stage in STAGES:
            rows = await conn.fetch(
                "UPDATE signals SET claim = NULL, updated_at = now(), reason = 'Its worker died.',"
                " status = CASE WHEN attempts >= $2 THEN $4 ELSE $5 END"
                " WHERE status = $3 AND heartbeat_at < now() - $1::interval RETURNING id",
                GONE_AFTER,
                MAX_ATTEMPTS,
                stage.working,
                stage.failed,
                stage.waiting,
            )
            ids += [row["id"] for row in rows]
        await conn.execute(
            "UPDATE runs SET status = 'interrupted', reason = 'Its worker died.', ended_at = now()"
            " WHERE signal_id = ANY ($1) AND status = 'running'",
            ids,
        )
    return ids


async def retry(store: Store, signal_id: int) -> str:
    """Queue a signal again for the stage that failed, with all its tries. Returns its new status."""
    for stage in STAGES:
        status: str | None = await store.pool.fetchval(
            "UPDATE signals SET status = $3, attempts = 0, reason = NULL, updated_at = now()"
            " WHERE id = $1 AND status = $2 RETURNING status",
            signal_id,
            stage.failed,
            stage.waiting,
        )
        if status is not None:
            return status
    signal = await get(store, signal_id)
    if signal is None:
        raise NotWaiting(f"There's no signal {signal_id}.")
    raise NotWaiting(f"Only a failed signal can be tried again, and {signal_id} is {signal['status']}.")


async def _update(
    store: Store, claimed: Claim, change: str, *args: object, conn: PoolConnectionProxy | None = None
) -> str | None:
    """Change a signal, if it's still this worker's, and return its status. `change` is SQL written here,
    never input."""
    status: str | None = await (conn or store.pool).fetchval(
        f"UPDATE signals SET {change} WHERE id = $1 AND claim = $2 RETURNING status",
        claimed.id,
        claimed.token,
        *args,
    )
    return status
