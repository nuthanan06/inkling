from __future__ import annotations

import json
from typing import Any

import pytest
from collector_contract import MAX_BATCH_EVENTS, BadBatch, Batch, read_batch


def body(**fields: Any) -> bytes:
    return json.dumps({"sent_at": "2026-12-22T14:02:15Z", "events": [{}], **fields}).encode()


def bad(raw: bytes) -> tuple[int, str, str]:
    result = read_batch(raw)
    assert isinstance(result, BadBatch), result
    return result.status, result.error, result.detail


def test_a_batch_keeps_its_events_raw() -> None:
    result = read_batch(body(events=[{"anything": 1}, "not even an object"], future_field=True))
    assert isinstance(result, Batch)
    assert result.events == [{"anything": 1}, "not even an object"]
    assert result.events_dropped == 0
    assert result.sent_at.isoformat() == "2026-12-22T14:02:15+00:00"


@pytest.mark.parametrize(
    ("raw", "detail"),
    [
        (b"{", "body: Expecting property name"),
        (b"[]", "body: must be a JSON object"),
        (b"\xff{}", "body: 'utf-8' codec can't decode"),
        (body(events=[]), "events: List should have at least 1 item"),
        (body(events={}), "events: Input should be a valid array"),
        (body(sent_at="2026-12-22T14:02:15"), "sent_at: Input should have timezone info"),
        (body(sent_at=1766412135), "sent_at: Input should be a valid datetime"),
        (body(events_dropped=-1), "events_dropped: Input should be greater than or equal to 0"),
        (body().replace(b"[{}]", b"[NaN]"), "body: NaN is not valid JSON"),
        (body().replace(b"[{}]", b"[-Infinity]"), "body: -Infinity is not valid JSON"),
    ],
)
def test_bad_bodies_are_400(raw: bytes, detail: str) -> None:
    status, error, message = bad(raw)
    assert (status, error) == (400, "bad_batch")
    assert message.startswith(detail), message


def test_deep_nesting_is_400_not_a_crash() -> None:
    nested = b'{"sent_at":"2026-12-22T14:02:15Z","events":[' + b"[" * 200_000 + b"]" * 200_000 + b"]}"
    assert bad(nested) == (400, "bad_batch", "body: nested too deeply")


def test_one_event_with_a_lone_surrogate_doesnt_fail_the_batch() -> None:
    result = read_batch(body(events=[{"name": "ok"}]).replace(b'"ok"', b'"\\ud83d"'))
    assert isinstance(result, Batch)
    assert result.events == [{"name": "\ud83d"}]


def test_too_many_events_is_413_and_comes_after_400() -> None:
    assert bad(body(events=[{}] * (MAX_BATCH_EVENTS + 1))) == (
        413,
        "batch_too_large",
        f"{MAX_BATCH_EVENTS + 1} events; the limit is {MAX_BATCH_EVENTS}",
    )
    assert isinstance(read_batch(body(events=[{}] * MAX_BATCH_EVENTS)), Batch)
    assert bad(body(events=[{}] * (MAX_BATCH_EVENTS + 1), events_dropped="x"))[0] == 400


@pytest.mark.parametrize("sent_at", ["9999-12-31T23:59:59Z", "1899-12-31T23:59:59Z", "2201-01-01T00:00:00Z"])
def test_the_sent_at_year_must_be_from_1900_to_2200(sent_at: str) -> None:
    assert bad(body(sent_at=sent_at)) == (400, "bad_batch", "sent_at: the year must be from 1900 to 2200")


@pytest.mark.parametrize("sent_at", ["1900-01-01T00:00:00Z", "2200-12-31T23:59:59Z"])
def test_the_edge_years_are_allowed(sent_at: str) -> None:
    assert isinstance(read_batch(body(sent_at=sent_at)), Batch)
