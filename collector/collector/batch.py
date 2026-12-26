"""POST /v1/batch: the contract's checks, in the contract's order, then storage.

401 bad key, 413 body too big, 400 not a batch, 413 too many events, then 200 with each event
judged on its own. The checks themselves are collector_contract's, shared with the stub.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from collector_contract import MAX_BATCH_BYTES, Accepted, BadBatch, judge, read_batch
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .store import Event, Store, StoreUnavailable

log = logging.getLogger("collector")


class WriteKeys:
    """Finds the app for a write key in constant time.

    Every configured key is compared, with no early exit, and the comparison is of SHA-256
    digests, so neither which key matched nor how long the keys are shows in the timing.
    """

    def __init__(self, keys: Mapping[str, str]) -> None:
        self._digests = [(_digest(key.encode()), app) for key, app in keys.items()]

    def app_for(self, key: str | None) -> str | None:
        if key is None:
            return None
        # Headers arrive decoded as Latin-1, so this gives back the bytes that were sent.
        given = _digest(key.encode("latin-1"))
        found = None
        for digest, app in self._digests:
            if hmac.compare_digest(given, digest):
                found = app
        return found


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


async def receive_batch(
    request: Request, *, keys: WriteKeys, store: Store, known_events: frozenset[str] | None
) -> JSONResponse:
    started = time.perf_counter()
    app = keys.app_for(request.headers.get("x-write-key"))
    if app is None:
        return _error(401, "bad_write_key", "missing or unknown X-Write-Key")

    try:
        body = await _read_limited(request)
    except ClientDisconnect:
        # A closed tab or a dropped connection: normal for browsers, so one line, not a traceback.
        log.info("app=%s the sender disconnected before its batch arrived", app)
        return _error(400, "bad_batch", "the body never finished arriving")
    if body is None:
        return _error(413, "batch_too_large", f"body is over {MAX_BATCH_BYTES} bytes")

    batch = read_batch(body)
    if isinstance(batch, BadBatch):
        return _error(batch.status, batch.error, batch.detail)

    received_at = _now()
    sent_at = batch.sent_at.isoformat()
    to_store: dict[str, Event] = {}
    repeats = 0
    rejected: list[dict[str, Any]] = []
    for raw in batch.events:
        verdict = judge(raw, known_events=known_events)
        if not isinstance(verdict, Accepted):
            rejected.append(verdict.to_json())
        elif verdict.event_id in to_store:
            repeats += 1  # the same event twice in one batch: the second is a duplicate
        else:
            # The canonical lowercase form, so "ABC…" and "abc…" are one event across batches too.
            to_store[verdict.event_id] = {
                **verdict.event,
                "event_id": verdict.event_id,
                "sent_at": sent_at,
                "received_at": received_at,
            }

    try:
        new = await store.insert(app, list(to_store.values())) if to_store else set()
    except StoreUnavailable:
        # Logged once by the store. Nothing was stored, so the resend loses nothing.
        return _error(503, "unavailable", "storage is unavailable; resend the batch later")
    except Exception as error:
        # 5xx makes the SDK resend the batch later, which is safe: stored events count as
        # duplicates then. Only the error's type is logged; its message could hold event data.
        log.error("app=%s storing a batch failed: %s", app, type(error).__name__)
        return _error(500, "internal_error", "couldn't store the batch; resend it later")

    accepted = len(new)
    duplicates = len(to_store) - accepted + repeats
    reasons = Counter(r["reason"] for r in rejected)
    # Counts and reasons only: never keys, bodies or property values.
    log.info(
        "app=%s events=%d accepted=%d duplicates=%d rejected=%d%s dropped=%d ms=%.1f",
        app,
        len(batch.events),
        accepted,
        duplicates,
        len(rejected),
        "".join(f" {reason}={count}" for reason, count in sorted(reasons.items())),
        batch.events_dropped,
        (time.perf_counter() - started) * 1000,
    )
    return JSONResponse({"accepted": accepted, "duplicates": duplicates, "rejected": rejected})


DRAIN_BYTES = 4 * MAX_BATCH_BYTES
"""How much of an oversized body is read (and thrown away) so the sender gets its 413.

Closing a connection with unread data makes the OS reset it, and a sender may then see a
network error instead of the 413 that tells it to split the batch. Past this much the body is
abandoned anyway: no SDK sends a batch 4 times the limit.
"""


async def _read_limited(request: Request) -> bytes | None:
    """The body, or None if it's over MAX_BATCH_BYTES. At most MAX_BATCH_BYTES is ever kept.

    A declared Content-Length over DRAIN_BYTES is refused before reading anything. Otherwise
    bytes past the limit are read and dropped, up to DRAIN_BYTES, so the 413 reaches the sender.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > DRAIN_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > DRAIN_BYTES:
            return None
        if size <= MAX_BATCH_BYTES:
            chunks.append(chunk)
    return b"".join(chunks) if size <= MAX_BATCH_BYTES else None


def _error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


def _now() -> str:
    """Milliseconds and Z, as the contract's examples write times."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
