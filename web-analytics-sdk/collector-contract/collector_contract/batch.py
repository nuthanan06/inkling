"""Reads a batch request body: everything about a batch that is checked before its events are."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

MAX_BATCH_EVENTS = 100
MIN_YEAR, MAX_YEAR = 1900, 2200
"""Years a timestamp or sent_at may have. Outside them, clock-skew correction can overflow a
date, and no real device clock is that far off."""
MAX_BATCH_BYTES = 500 * 1024


@dataclass(frozen=True)
class Batch:
    sent_at: datetime
    events_dropped: int
    events: list[Any]
    """Raw events, still unchecked, so each one can be judged on its own."""


@dataclass(frozen=True)
class BadBatch:
    """The whole request fails: 400 when the body isn't a batch, 413 when it has too many events."""

    status: Literal[400, 413]
    error: Literal["bad_batch", "batch_too_large"]
    detail: str


class _Shell(BaseModel):
    """The batch fields other than its events. Unknown fields are ignored, as v1 requires."""

    model_config = ConfigDict(extra="ignore", strict=True)

    sent_at: AwareDatetime
    events_dropped: int = Field(default=0, ge=0)
    events: list[None] = Field(min_length=1)


def read_batch(body: bytes) -> Batch | BadBatch:
    """Parse and check a request body of at most MAX_BATCH_BYTES, which the caller enforces.

    The body is parsed with the standard library, not Pydantic, so that one event holding a
    lone surrogate (half an emoji, e.g. from a string cut in the middle) is rejected on its own
    by judge() instead of failing the whole batch.
    """
    try:
        # NaN and Infinity aren't JSON. A strict parser fails the whole body on one, so reject
        # them here too, or the SDKs' tests pass here and lose whole batches elsewhere.
        parsed = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except ValueError as error:  # includes UnicodeDecodeError and JSONDecodeError
        return BadBatch(400, "bad_batch", f"body: {error}")
    except RecursionError:
        return BadBatch(400, "bad_batch", "body: nested too deeply")
    if not isinstance(parsed, dict):
        return BadBatch(400, "bad_batch", "body: must be a JSON object")

    events = parsed.get("events")
    shell = {key: parsed[key] for key in ("sent_at", "events_dropped") if key in parsed}
    if "events" in parsed:
        # The shell only checks that events is a non-empty list; judge() checks each event.
        shell["events"] = [None] * len(events) if isinstance(events, list) else events
    try:
        checked = _Shell.model_validate_json(json.dumps(shell))
    except ValidationError as error:
        first = error.errors(include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "body"
        return BadBatch(400, "bad_batch", f"{where}: {first['msg']}")
    assert isinstance(events, list)
    if not MIN_YEAR <= checked.sent_at.year <= MAX_YEAR:
        return BadBatch(400, "bad_batch", f"sent_at: the year must be from {MIN_YEAR} to {MAX_YEAR}")

    if len(events) > MAX_BATCH_EVENTS:
        return BadBatch(413, "batch_too_large", f"{len(events)} events; the limit is {MAX_BATCH_EVENTS}")
    return Batch(checked.sent_at, checked.events_dropped, events)


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")
