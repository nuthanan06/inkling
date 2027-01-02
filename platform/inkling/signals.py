"""Signals waiting their turn, and the person's answer to each finding.

A signal goes pending -> running -> needs_approval -> approved or rejected. A finding that there's no real
problem, or that data is missing, has nothing to approve, so its signal is closed.
"""

from __future__ import annotations

from collections.abc import Sequence

import asyncpg

from inkling.models import Finding, Signal
from inkling.store import Store, clean

WAITING = ("needs_approval",)
WITH_FINDINGS = ("needs_approval", "approved", "rejected", "closed")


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
        "UPDATE signals SET status = $2, reason = $3, updated_at = now(), decided_at = now()"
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
