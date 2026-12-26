"""Judges each event in a batch on its own, as the collector contract requires."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from .batch import MAX_YEAR, MIN_YEAR
from .generated.event_schema import AnalyticsEvent, Context, Traits, Viewport
from .personal_data import find_personal_data

MAX_EVENT_BYTES = 32 * 1024

# When one event breaks several rules, report the most basic problem first.
_REASON_BY_FIELD = {"timestamp": "bad_timestamp", "properties": "bad_property"}
_REASON_PRIORITY = ("bad_envelope", "bad_timestamp", "bad_property")

# Characters Postgres text and jsonb can't hold: NUL, and lone surrogates (half of a UTF-16 pair,
# left when a string is cut in the middle of an emoji). Valid JSON can carry both as \u escapes.
_UNSTORABLE_CHAR = re.compile("[\x00\ud800-\udfff]")

# Optional fields the schema lets senders leave out but not send as null. The generated models
# can't tell the two apart (an optional field becomes `X | None = None`), so judge checks them.
_NOT_NULLABLE = (
    ("context", "app_version"),
    ("context", "viewport"),
    ("context", "traits"),
    ("context", "traits", "role"),
)


@dataclass(frozen=True)
class Rejected:
    event_id: str | None
    reason: str
    detail: str

    def to_json(self) -> dict[str, Any]:
        return {"event_id": self.event_id, "reason": self.reason, "detail": self.detail}


@dataclass(frozen=True)
class Accepted:
    event_id: str
    event: dict[str, Any]


def judge(
    raw: Any,
    *,
    known_events: frozenset[str] | None,
) -> Accepted | Rejected:
    """Accept or reject one event. Never raises, so one odd event can't fail its batch."""
    try:
        return _judge(raw, known_events)
    except RecursionError:
        # Deep nesting that json.loads still parsed (about 1,000 levels) is too deep to check.
        return Rejected(_echoable_id(raw), "bad_envelope", "event: nested too deeply")


def _echoable_id(raw: Any) -> str | None:
    """The event_id to send back in a rejection, or None if it can't go in a JSON response:
    a lone surrogate (half an emoji) can't be encoded, so it would fail the whole response."""
    event_id = raw.get("event_id") if isinstance(raw, dict) else None
    if not isinstance(event_id, str) or _UNSTORABLE_CHAR.search(event_id):
        return None
    return event_id


_TIMESTAMP = TypeAdapter(AwareDatetime)


def _timestamp_year(value: Any) -> int | None:
    """The timestamp's year, or None if it isn't a valid timestamp (Pydantic reports that)."""
    if not isinstance(value, str):
        return None
    try:
        return _TIMESTAMP.validate_json(json.dumps(value), strict=True).year
    except ValidationError:
        return None


def _judge(raw: Any, known_events: frozenset[str] | None) -> Accepted | Rejected:
    event_id = _echoable_id(raw)

    if not isinstance(raw, dict):
        return Rejected(None, "bad_envelope", "event is not a JSON object")

    unstorable = _first_unstorable(raw, ())
    # Validated with unstorable values swapped for harmless ones, so the event's other problems
    # are still found and the most basic one is reported.
    encoded = json.dumps(
        _storable_copy(raw) if unstorable else raw, separators=(",", ":"), ensure_ascii=False
    ).encode()
    # UTF-8 bytes of compact JSON, as the SDKs measure. json.dumps escapes non-ASCII by default,
    # which would count "é" as 6 bytes instead of 2.
    if len(encoded) > MAX_EVENT_BYTES:
        return Rejected(
            event_id, "bad_envelope", f"event is {len(encoded)} bytes; the limit is {MAX_EVENT_BYTES}"
        )

    # The first problem found for each reason. An unstorable value goes first: Pydantic only saw
    # its replacement, so its message about the same field would be confusing.
    by_reason: dict[str, str] = dict([unstorable]) if unstorable else {}
    try:
        # Strict JSON mode: no coercion, so a unix-number timestamp or a numeric user_id is an error.
        parsed = AnalyticsEvent.model_validate_json(encoded, strict=True)
    except ValidationError as error:
        parsed = None
        for reason, detail in _reasons_from(error).items():
            by_reason.setdefault(reason, detail)
    null_field = _null_optional_field(raw)
    if null_field:
        by_reason.setdefault("bad_envelope", f"{null_field}: must be omitted, not null")
    year = _timestamp_year(raw.get("timestamp"))
    if year is not None and not MIN_YEAR <= year <= MAX_YEAR:
        by_reason.setdefault("bad_timestamp", f"timestamp: the year must be from {MIN_YEAR} to {MAX_YEAR}")
    if by_reason:
        reason = next(r for r in _REASON_PRIORITY if r in by_reason)
        return Rejected(event_id, reason, by_reason[reason])
    assert parsed is not None

    found = find_personal_data(raw)
    if found:
        return Rejected(event_id, "personal_data", found)

    if known_events is not None and parsed.name not in known_events:
        return Rejected(event_id, "unknown_event", f"{parsed.name} is not in the tracking plan")

    return Accepted(str(parsed.event_id), _known_fields_only(raw))


def _first_unstorable(value: Any, path: tuple[str, ...]) -> tuple[str, str] | None:
    """Find the first value that is valid JSON but can't be stored, anywhere in the event:
    an unstorable character, or a number too big for a float (1e400 parses as infinity).

    Returns (reason, detail): bad_property inside properties, bad_envelope anywhere else.
    """
    problem = None
    if isinstance(value, str):
        problem = _string_problem(value)
    elif isinstance(value, float) and not math.isfinite(value):
        problem = "number is too large"
    elif isinstance(value, dict):
        for key, child in value.items():
            key_problem = _string_problem(key)
            if key_problem:
                return _located(path, f"a key {key_problem}")
            found = _first_unstorable(child, (*path, key))
            if found:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = _first_unstorable(child, (*path, str(index)))
            if found:
                return found
    return _located(path, problem) if problem else None


def _string_problem(text: str) -> str | None:
    found = _UNSTORABLE_CHAR.search(text)
    if not found:
        return None
    if found.group() == "\x00":
        return "contains the NUL character (\\u0000)"
    return "contains a lone surrogate (half of an emoji or other character)"


def _located(path: tuple[str, ...], problem: str) -> tuple[str, str]:
    reason = "bad_property" if path[:1] == ("properties",) else "bad_envelope"
    return reason, f"{'.'.join(path) or 'event'}: {problem}"


def _storable_copy(value: Any) -> Any:
    """The event with each unstorable value replaced by one of the same type and length."""
    if isinstance(value, str):
        return _UNSTORABLE_CHAR.sub("\ufffd", value)
    if isinstance(value, float) and not math.isfinite(value):
        return 0.0
    if isinstance(value, dict):
        return {_storable_copy(key): _storable_copy(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_storable_copy(child) for child in value]
    return value


def _null_optional_field(raw: dict[str, Any]) -> str | None:
    """Return the first optional field sent as null, as a dotted path, or None."""
    for path in _NOT_NULLABLE:
        parent: Any = raw
        for key in path[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if isinstance(parent, dict) and path[-1] in parent and parent[path[-1]] is None:
            return ".".join(path)
    return None


def _known_fields_only(raw: dict[str, Any]) -> dict[str, Any]:
    """Drop fields v1 doesn't define, so nothing unchecked (personal data included) is stored.

    The event is otherwise stored exactly as sent: property values and timestamps keep their
    original form instead of Pydantic's re-serialization.
    """
    event = {key: value for key, value in raw.items() if key in AnalyticsEvent.model_fields}
    context = {key: value for key, value in raw["context"].items() if key in Context.model_fields}
    for key, model in (("viewport", Viewport), ("traits", Traits)):
        if isinstance(context.get(key), dict):
            context[key] = {k: v for k, v in context[key].items() if k in model.model_fields}
    event["context"] = context
    return event


def _reasons_from(error: ValidationError) -> dict[str, str]:
    """The first problem Pydantic found for each reason."""
    by_reason: dict[str, str] = {}
    for item in error.errors(include_url=False):
        loc = item["loc"]
        field = str(loc[0]) if loc else ""
        reason = _REASON_BY_FIELD.get(field, "bad_envelope")
        if field == "properties" and len(loc) >= 2:
            # The generated union's member names make Pydantic's own messages hard to read here.
            if len(loc) >= 3 and loc[2] == "[key]":
                message = "keys must be snake_case and at most 64 characters"
            else:
                message = "values must be a string of at most 1024 characters, a number, a boolean or null"
            by_reason.setdefault(reason, f"properties.{loc[1]}: {message}")
            continue
        where = ".".join(str(part) for part in loc) or "event"
        by_reason.setdefault(reason, f"{where}: {item['msg']}")
    return by_reason
