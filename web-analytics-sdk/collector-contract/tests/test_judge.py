"""judge() is a pure function, so it is tested directly. The stub's HTTP tests cover the rest."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from collector_contract import MAX_EVENT_BYTES, Accepted, Rejected, judge


def make_event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event_id": str(uuid.uuid4()),
        "name": "csv_exported",
        "source": "client",
        "user_id": "u_123",
        "session_id": str(uuid.uuid4()),
        "target_type": "delegate",
        "target_id": "d_456",
        "page": "/delegates",
        "timestamp": "2026-12-22T14:02:11.120Z",
        "schema_version": 1,
        "context": {"sdk_version": "0.0.0", "app_version": "1.4.2"},
        "properties": {"row_count": 42, "format": "csv"},
    }
    event.update(overrides)
    return event


def rejection(raw: Any, known_events: frozenset[str] | None = None) -> tuple[str, str]:
    verdict = judge(raw, known_events=known_events)
    assert isinstance(verdict, Rejected), verdict
    return verdict.reason, verdict.detail


def test_a_valid_event_is_accepted_with_only_v1_fields() -> None:
    event = make_event(extra="dropped")
    event["context"]["future_field"] = 1
    verdict = judge(event, known_events=None)
    assert isinstance(verdict, Accepted)
    assert verdict.event_id == event["event_id"]
    assert "extra" not in verdict.event
    assert "future_field" not in verdict.event["context"]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("a\x00b", "NUL character"),
        ("cut \ud83d", "lone surrogate"),
        ("\ude00 cut", "lone surrogate"),
    ],
)
def test_unstorable_characters_are_rejected_where_they_are(text: str, problem: str) -> None:
    reason, detail = rejection(make_event(properties={"format": text}))
    assert reason == "bad_property"
    assert detail.startswith("properties.format:")
    assert problem in detail

    reason, detail = rejection(make_event(page=f"/d{text}"))
    assert (reason, detail.split(":")[0]) == ("bad_envelope", "page")
    assert problem in detail


def test_they_arrive_as_json_escapes() -> None:
    body = json.dumps(make_event()).replace('"csv"', '"cut \\ud83d"')
    assert rejection(json.loads(body))[0] == "bad_property"


def test_unstorable_characters_in_keys_and_unknown_fields_are_rejected() -> None:
    reason, detail = rejection(make_event(note_x="\x00"))
    assert (reason, detail.split(":")[0]) == ("bad_envelope", "note_x")

    assert rejection(make_event(properties={"row\x00count": 1})) == (
        "bad_property",
        "properties: a key contains the NUL character (\\u0000)",
    )

    event = make_event()
    event["context"]["future"] = ["ok", "\x00"]
    reason, detail = rejection(event)
    assert (reason, detail.split(":")[0]) == ("bad_envelope", "context.future.1")


def test_a_paired_surrogate_is_a_normal_character() -> None:
    body = json.dumps(make_event()).replace('"csv"', '"\\ud83d\\ude00"')
    verdict = judge(json.loads(body), known_events=None)
    assert isinstance(verdict, Accepted)
    assert verdict.event["properties"]["format"] == "\U0001f600"


def test_a_number_too_big_for_a_float_is_rejected() -> None:
    # json.loads reads 1e400 as infinity.
    # Only the row_count value: the event's random IDs can contain "42" too.
    event = json.loads(json.dumps(make_event()).replace('"row_count": 42', '"row_count": 1e400'))
    assert rejection(event) == ("bad_property", "properties.row_count: number is too large")


def test_envelope_problems_outrank_unstorable_properties() -> None:
    event = make_event(user_id=7, properties={"format": "\x00"})
    assert rejection(event) == ("bad_envelope", "user_id: Input should be a valid string")


def test_an_unstorable_character_doesnt_hide_a_bad_property_type() -> None:
    event = make_event(properties={"format": "\x00", "nested": {"a": 1}})
    assert rejection(event)[0] == "bad_property"


def test_null_optional_fields_outrank_a_bad_timestamp() -> None:
    event = make_event(timestamp="nope")
    event["context"]["app_version"] = None
    assert rejection(event) == ("bad_envelope", "context.app_version: must be omitted, not null")


def test_reason_priority() -> None:
    assert rejection(make_event(timestamp="nope", properties={"x": {}}))[0] == "bad_timestamp"
    both = make_event(properties={"note": "ada@example.com"})
    assert rejection(both, frozenset({"other_event"}))[0] == "personal_data"
    assert rejection(make_event(), frozenset({"other_event"}))[0] == "unknown_event"


def test_size_is_measured_in_utf8_bytes_of_compact_json() -> None:
    room = MAX_EVENT_BYTES - len(json.dumps(make_event(padding=""), separators=(",", ":")))
    # "é" is 2 bytes in UTF-8 (6 if it were escaped), so this fills the event exactly.
    padding = "é" * (room // 2) + "a" * (room % 2)
    assert isinstance(judge(make_event(padding=padding), known_events=None), Accepted)
    reason, detail = rejection(make_event(padding=padding + "a"))
    assert (reason, detail) == ("bad_envelope", f"event is {MAX_EVENT_BYTES + 1} bytes; the limit is 32768")


def test_an_event_id_that_cant_be_sent_back_is_left_out_of_the_rejection() -> None:
    # Half an emoji can't be encoded in the JSON response, so echoing it would fail the batch.
    verdict = judge(make_event(event_id="\ud83d"), known_events=None)
    assert isinstance(verdict, Rejected)
    assert (verdict.event_id, verdict.reason) == (None, "bad_envelope")
    assert judge(make_event(event_id="a\x00b"), known_events=None).event_id is None


def test_deep_nesting_is_rejected_not_raised() -> None:
    nested: Any = []
    for _ in range(5000):
        nested = [nested]
    event = make_event()
    event["context"]["x"] = nested
    verdict = judge(event, known_events=None)
    assert verdict == Rejected(event["event_id"], "bad_envelope", "event: nested too deeply")


@pytest.mark.parametrize(
    ("timestamp", "ok"),
    [
        ("1900-01-01T00:00:00Z", True),
        ("2200-12-31T23:59:59Z", True),
        ("1899-12-31T23:59:59Z", False),
        ("2201-01-01T00:00:00Z", False),
        ("9999-12-31T23:59:59Z", False),  # found in review: overflowed skew correction, a 500
        ("0001-01-01T00:00:00+00:00", False),
    ],
)
def test_the_timestamp_year_must_be_from_1900_to_2200(timestamp: str, ok: bool) -> None:
    event = make_event(timestamp=timestamp)
    if ok:
        assert isinstance(judge(event, known_events=None), Accepted)
    else:
        assert rejection(event) == ("bad_timestamp", "timestamp: the year must be from 1900 to 2200")


def test_a_far_off_year_still_outranks_a_bad_property() -> None:
    assert rejection(make_event(timestamp="9999-12-31T23:59:59Z", properties={"x": {}}))[0] == "bad_timestamp"
