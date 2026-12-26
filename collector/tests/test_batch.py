"""POST /v1/batch follows the collector contract."""

from __future__ import annotations

import asyncio
import json
import re
import tracemalloc
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from collector import Config, MemoryStore
from collector.batch import WriteKeys, _read_limited
from collector.store import Event

from .conftest import BATCH_RESPONSE, EVENT, Post, make_batch, make_event, poster


def error_of(response: Any) -> tuple[int, str]:
    body = response.json()
    assert set(body) == {"error", "detail"}
    return response.status_code, body["error"]


def test_a_valid_batch_is_stored_under_its_app(post: Post, store: MemoryStore) -> None:
    events = [make_event(), make_event(name="delegate_updated", properties={})]
    response = post(make_batch(events))

    assert response.status_code == 200
    BATCH_RESPONSE.validate(response.json())
    assert response.json() == {"accepted": 2, "duplicates": 0, "rejected": []}
    assert [(app, e["event_id"]) for app, e in store.events] == [("demo", e["event_id"]) for e in events]
    for _, event in store.events:
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", event.pop("received_at"))
        EVENT.validate(event)


def test_the_write_key_decides_the_app(post: Post, store: MemoryStore) -> None:
    post(make_batch([make_event()]), key="wk_other")
    assert [app for app, _ in store.events] == ["ssicsim"]


def test_only_v1_fields_are_stored_and_received_at_is_the_collectors(post: Post, store: MemoryStore) -> None:
    event = make_event(received_at="1999-01-01T00:00:00Z", extra="dropped")
    post(make_batch([event]))
    [(_, stored)] = store.events
    assert "extra" not in stored
    assert stored["received_at"] != "1999-01-01T00:00:00Z"
    assert stored["sent_at"] == "2026-12-22T14:02:15+00:00"  # the batch's, for skew correction


def test_duplicates_within_a_batch_across_batches_and_per_app(post: Post, store: MemoryStore) -> None:
    first, second = make_event(), make_event()
    assert post(make_batch([first, first, second])).json() == {"accepted": 2, "duplicates": 1, "rejected": []}
    assert post(make_batch([second])).json() == {"accepted": 0, "duplicates": 1, "rejected": []}
    # Another app can store the same event_id: they don't share storage.
    assert post(make_batch([second]), key="wk_other").json()["accepted"] == 1
    assert len(store.events) == 3


def test_a_bad_event_is_rejected_alone(post: Post, store: MemoryStore) -> None:
    bad = make_event(timestamp=1766412131)
    response = post(make_batch([bad, make_event()]))
    BATCH_RESPONSE.validate(response.json())
    assert response.json()["accepted"] == 1
    assert [(r["event_id"], r["reason"]) for r in response.json()["rejected"]] == [
        (bad["event_id"], "bad_timestamp")
    ]
    assert len(store.events) == 1


def test_unknown_events_when_a_tracking_plan_is_set(make_client: Callable[..., TestClient]) -> None:
    client = make_client(Config(write_keys={"wk_test": "demo"}, known_events=frozenset({"csv_exported"})))
    body = poster(client)(make_batch([make_event(), make_event(name="row_deleted")])).json()
    assert body["accepted"] == 1
    assert [r["reason"] for r in body["rejected"]] == ["unknown_event"]


@pytest.mark.parametrize("key", [None, "", "wk_nope", "wk_tes", "wk_testx", "WK_TEST"])
def test_bad_write_key_is_401(post: Post, key: str | None) -> None:
    assert error_of(post(make_batch([make_event()]), key=key)) == (401, "bad_write_key")


def test_checks_run_in_the_contracts_order(post: Post) -> None:
    too_big = b"{" + b" " * 512_000 + b"}"
    many = make_batch([make_event() for _ in range(101)])
    assert error_of(post(too_big, key="wk_nope")) == (401, "bad_write_key")
    assert error_of(post(too_big)) == (413, "batch_too_large")
    assert error_of(post({**many, "sent_at": "yesterday"})) == (400, "bad_batch")
    assert error_of(post(many)) == (413, "batch_too_large")


def test_the_size_limit_is_512000_bytes(post: Post) -> None:
    body = json.dumps(make_batch([make_event()])).encode()
    exactly = body[:-1] + b" " * (512_000 - len(body)) + b"}"
    assert len(exactly) == 512_000
    assert post(exactly).status_code == 200
    assert error_of(post(exactly[:-1] + b" }")) == (413, "batch_too_large")


@pytest.mark.parametrize(
    "body", [b"", b"{", b"[]", b"null", json.dumps(make_batch([])), json.dumps(make_batch([], sent_at=1))]
)
def test_invalid_batch_is_400(post: Post, body: bytes | str) -> None:
    assert error_of(post(body)) == (400, "bad_batch")


class FailingStore(MemoryStore):
    """Fails the first insert, like a database that briefly went away."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def insert(self, app: str, events: Sequence[Event]) -> set[str]:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("password=hunter2 event=secret-value")
        return await super().insert(app, events)


def test_a_storage_failure_is_500_and_resending_works(
    make_client: Callable[..., TestClient], caplog: pytest.LogCaptureFixture
) -> None:
    post = poster(make_client(store_=FailingStore()))
    batch = make_batch([make_event()])
    assert error_of(post(batch)) == (500, "internal_error")
    assert post(batch).json() == {"accepted": 1, "duplicates": 0, "rejected": []}
    assert "hunter2" not in caplog.text
    assert "secret-value" not in caplog.text


def test_logs_have_counts_never_keys_bodies_or_values(post: Post, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="collector")
    events = [make_event(properties={"format": "secret-value"}), make_event(properties={"x": {"nested": 1}})]
    post(make_batch(events))
    post(b"{not json secret-body", key="wk_test")

    [line] = [r.getMessage() for r in caplog.records if "events=" in r.getMessage()]
    assert re.fullmatch(
        r"app=demo events=2 accepted=1 duplicates=0 rejected=1 bad_property=1 dropped=0 ms=[\d.]+", line
    )
    for secret in ("wk_test", "secret-value", "secret-body", events[0]["event_id"]):
        assert secret not in caplog.text


def test_write_keys_match_exactly_and_find_the_app() -> None:
    keys = WriteKeys({"wk_abc": "ssicsim", "wk_xyz": "demo"})
    assert keys.app_for("wk_xyz") == "demo"
    assert keys.app_for("wk_abc") == "ssicsim"
    assert keys.app_for("wk_ab") is None
    assert keys.app_for("wk_abc ") is None
    assert keys.app_for("wk_\xe1bc") is None  # a header byte outside ASCII, decoded as Latin-1
    assert keys.app_for(None) is None


def test_an_oversized_body_is_never_held_in_memory() -> None:
    """4 MB arrives in 64 KiB chunks; at most the 512,000-byte limit is kept while reading."""
    chunk = b" " * 0x10000
    remaining = [64]

    async def receive() -> dict[str, Any]:
        remaining[0] -= 1
        return {"type": "http.request", "body": chunk, "more_body": remaining[0] > 0}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    tracemalloc.start()
    try:
        assert asyncio.run(_read_limited(request)) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert remaining[0] > 0, "it read past DRAIN_BYTES"
    assert peak < 1_000_000


@pytest.mark.parametrize(
    ("field", "value", "echoed"),
    [
        ("event_id", '"\\ud83d"', False),  # half an emoji: can't be sent back in the response
        ("page", "[" * 1200 + "]" * 1200, True),  # parses, but too deep to check
    ],
)
def test_odd_events_never_fail_the_batch(
    post: Post, store: MemoryStore, field: str, value: str, echoed: bool
) -> None:
    """Found in review: both used to make the whole batch a 500, which the SDK resends forever."""
    bad, good = make_event(**{field: "PLACEHOLDER"}), make_event()
    response = post(json.dumps(make_batch([bad, good])).replace('"PLACEHOLDER"', value))
    assert response.status_code == 200
    BATCH_RESPONSE.validate(response.json())
    [rejected] = response.json()["rejected"]
    assert (rejected["event_id"], rejected["reason"]) == (bad["event_id"] if echoed else None, "bad_envelope")
    assert [e["event_id"] for _, e in store.events] == [good["event_id"]]


def test_an_event_id_in_capitals_is_the_same_event(post: Post, store: MemoryStore) -> None:
    event = make_event()
    assert post(make_batch([{**event, "event_id": event["event_id"].upper()}])).json()["accepted"] == 1
    assert post(make_batch([event])).json() == {"accepted": 0, "duplicates": 1, "rejected": []}
    assert [e["event_id"] for _, e in store.events] == [event["event_id"]]  # stored lowercase


def test_a_far_off_timestamp_year_rejects_only_that_event(post: Post, store: MemoryStore) -> None:
    """Found in review: year 9999 overflowed clock-skew correction, a 500 for the whole batch."""
    odd, good = make_event(timestamp="9999-12-31T23:59:59Z"), make_event()
    response = post(make_batch([odd, good]))
    assert response.status_code == 200
    assert response.json()["rejected"] == [
        {
            "event_id": odd["event_id"],
            "reason": "bad_timestamp",
            "detail": "timestamp: the year must be from 1900 to 2200",
        }
    ]
    assert [e["event_id"] for _, e in store.events] == [good["event_id"]]


def test_a_far_off_sent_at_year_is_a_400(post: Post) -> None:
    assert error_of(post(make_batch([make_event()], sent_at="9999-12-31T23:59:59Z"))) == (400, "bad_batch")
