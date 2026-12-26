"""Every request goes to the stub and to the collector, and they must answer alike: the SDKs are
tested against the stub, so where the collector answers differently, the SDKs' tests mean nothing.

The answers are also checked against the contract (web-analytics-sdk/schema), so the two can't
agree on something wrong.
"""

from __future__ import annotations

import copy
import json
import os
import uuid
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from .servers import REPO, WRITE_KEY, Server

BATCHES = REPO / "conformance" / "batches"
SCHEMA_DIR = REPO / "web-analytics-sdk" / "schema"
MAX_BATCH_BYTES = 500 * 1024
MAX_BATCH_EVENTS = 100


def _validator(ref: str) -> Draft202012Validator:
    resources = []
    for path in SCHEMA_DIR.glob("*.schema.json"):
        schema = json.loads(path.read_text())
        resources.append((schema["$id"], Resource.from_contents(schema)))
    return Draft202012Validator(
        {"$ref": "https://github.com/nuthanan06/web-analytics-sdk/schema/" + ref},
        registry=Registry().with_resources(resources),
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )


BATCH_RESPONSE = _validator("collector.schema.json#/$defs/BatchResponse")


def event(**overrides: Any) -> dict[str, Any]:
    """A valid browser event with a new event_id; pass fields to override them."""
    return {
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
        "context": {
            "sdk_version": "1.0.0",
            "app_version": "1.4.2",
            "viewport": {"width": 1440, "height": 900},
        },
        "properties": {"row_count": 42, "format": "csv"},
        **overrides,
    }


def batch(events: list[Any], **overrides: Any) -> dict[str, Any]:
    return {"sent_at": "2026-12-22T14:02:15Z", "events_dropped": 0, "events": events, **overrides}


def sdk_batch(name: str) -> dict[str, Any]:
    """A batch an SDK really sent (see batches/), with new event IDs, so every run's are new."""
    (sent,) = json.loads((BATCHES / f"{name}.json").read_text())
    sent = copy.deepcopy(sent)
    for each in sent["events"]:
        each["event_id"] = str(uuid.uuid4())
    assert isinstance(sent, dict)
    return sent


class Answers:
    """One request's answer from each server, compared with the stub's."""

    def __init__(self, responses: dict[str, httpx.Response]) -> None:
        self.responses = responses
        self.stub = responses["stub"]

    def same(self, *, except_detail: bool = False) -> httpx.Response:
        """Asserts every server gave the stub's status and body, and returns the stub's answer.
        except_detail leaves the error's human-readable detail out, where it's known to differ."""
        expected = _answer(self.stub, except_detail)
        for name, response in self.responses.items():
            assert _answer(response, except_detail) == expected, f"{name} answered differently from the stub"
        if self.stub.status_code == 200:
            for response in self.responses.values():
                BATCH_RESPONSE.validate(response.json())
        return self.stub


def _answer(response: httpx.Response, except_detail: bool) -> tuple[int, Any]:
    body = response.json()
    if except_detail and isinstance(body, dict):
        body = {key: value for key, value in body.items() if key != "detail"}
    return response.status_code, body


@pytest.fixture
def send(servers: list[Server]) -> Any:
    def send(body: Any, *, write_key: str | None = WRITE_KEY, raw: bytes | None = None) -> Answers:
        content = raw if raw is not None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if write_key is not None:
            headers["X-Write-Key"] = write_key
        return Answers(
            {
                server.name: httpx.post(
                    f"{server.url}/v1/batch", content=content, headers=headers, timeout=10
                )
                for server in servers
            }
        )

    return send


def test_every_server_is_running(servers: list[Server]) -> None:
    names = [server.name for server in servers]
    expected = ["stub", "collector-memory"]
    if os.environ.get("TEST_DATABASE_URL"):
        expected.append("collector-postgres")
    assert names == expected
    for server in servers:
        assert httpx.get(f"{server.url}/healthz").json() == {"ok": True}


# ── Batches the SDKs really send ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sdk", ["js-sdk", "py-sdk"])
def test_an_sdk_batch_is_accepted_whole(send: Any, sdk: str) -> None:
    sent = sdk_batch(sdk)
    answer = send(sent).same()
    assert answer.json() == {"accepted": len(sent["events"]), "duplicates": 0, "rejected": []}


@pytest.mark.parametrize("sdk", ["js-sdk", "py-sdk"])
def test_a_resent_sdk_batch_is_all_duplicates(send: Any, sdk: str) -> None:
    sent = sdk_batch(sdk)
    send(sent).same()
    answer = send(sent).same()
    assert answer.json() == {"accepted": 0, "duplicates": len(sent["events"]), "rejected": []}


# ── Duplicates ────────────────────────────────────────────────────────────────────────────────


def test_an_event_id_in_capitals_is_the_same_event(send: Any) -> None:
    first = event()
    send(batch([first])).same()
    answer = send(batch([{**first, "event_id": first["event_id"].upper()}])).same()
    assert answer.json() == {"accepted": 0, "duplicates": 1, "rejected": []}


def test_the_same_event_twice_in_one_batch_is_one_duplicate(send: Any) -> None:
    twice = event()
    answer = send(batch([twice, twice, event()])).same()
    assert answer.json() == {"accepted": 2, "duplicates": 1, "rejected": []}


# ── Events rejected one by one ────────────────────────────────────────────────────────────────

REJECTED = {
    "bad source": (event(source="elsewhere"), "bad_envelope"),
    "no event_id": ({k: v for k, v in event().items() if k != "event_id"}, "bad_envelope"),
    "not an object": ("csv_exported", "bad_envelope"),
    "over 32 KB": (event(properties={"note": "x" * 33_000}), "bad_envelope"),
    "timestamp not a date": (event(timestamp="yesterday"), "bad_timestamp"),
    "timestamp without a zone": (event(timestamp="2026-12-22T14:02:11"), "bad_timestamp"),
    "timestamp in year 9999": (event(timestamp="9999-12-31T23:59:59Z"), "bad_timestamp"),
    "nested property": (event(properties={"filter": {"status": "open"}}), "bad_property"),
    "null byte in a property": (event(properties={"note": "a\u0000b"}), "bad_property"),
    "email in a property": (event(properties={"note": "from ada@example.com"}), "personal_data"),
    "not in the tracking plan": (event(name="thing_happened"), "unknown_event"),
    "two problems": (event(source="elsewhere", timestamp="yesterday"), "bad_envelope"),
}


@pytest.mark.parametrize("case", REJECTED, ids=list(REJECTED))
def test_a_bad_event_is_rejected_alone(send: Any, case: str) -> None:
    bad, reason = REJECTED[case]
    good = event()
    answer = send(batch([good, bad])).same()
    body = answer.json()
    assert (body["accepted"], body["duplicates"]) == (1, 0)
    assert [rejection["reason"] for rejection in body["rejected"]] == [reason]


def test_every_reason_in_one_batch(send: Any) -> None:
    """The order of the rejections, and their details, match too."""
    events = [bad for bad, _ in REJECTED.values()]
    answer = send(batch(events)).same()
    assert len(answer.json()["rejected"]) == len(REJECTED)


# ── Whole batches refused ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "write_key", "body", "status", "error"),
    [
        ("no write key", None, batch([event()]), 401, "bad_write_key"),
        ("unknown write key", "wk_nope", batch([event()]), 401, "bad_write_key"),
        ("not JSON", WRITE_KEY, b"{not json", 400, "bad_batch"),
        ("a list", WRITE_KEY, [event()], 400, "bad_batch"),
        ("no sent_at", WRITE_KEY, {"events": [event()]}, 400, "bad_batch"),
        ("no events", WRITE_KEY, {"sent_at": "2026-12-22T14:02:15Z"}, 400, "bad_batch"),
        ("an empty events list", WRITE_KEY, batch([]), 400, "bad_batch"),
        (
            "sent_at in year 9999",
            WRITE_KEY,
            batch([event()], sent_at="9999-12-31T23:59:59Z"),
            400,
            "bad_batch",
        ),
        (
            "too many events",
            WRITE_KEY,
            batch([event() for _ in range(MAX_BATCH_EVENTS + 1)]),
            413,
            "batch_too_large",
        ),
    ],
)
def test_a_bad_batch_is_refused_whole(
    send: Any, case: str, write_key: str | None, body: Any, status: int, error: str
) -> None:
    raw = body if isinstance(body, bytes) else None
    answer = send(body, write_key=write_key, raw=raw).same()
    assert (answer.status_code, answer.json()["error"]) == (status, error), case


def test_a_body_over_the_limit_is_413(send: Any) -> None:
    # The detail differs: the stub reads the whole body and says how big it was, while the
    # collector stops reading at the limit, so it can't.
    big = json.dumps(batch([event(properties={"note": "x" * (MAX_BATCH_BYTES + 1)})])).encode()
    answer = send(None, raw=big).same(except_detail=True)
    assert (answer.status_code, answer.json()["error"]) == (413, "batch_too_large")


def test_a_bad_write_key_comes_before_a_too_big_body(send: Any) -> None:
    big = b"x" * (MAX_BATCH_BYTES + 1)
    answer = send(None, raw=big, write_key="wk_nope").same()
    assert answer.status_code == 401


# ── The browser's view ────────────────────────────────────────────────────────────────────────


def test_a_browser_may_send_from_another_origin(servers: list[Server]) -> None:
    for server in servers:
        preflight = httpx.options(
            f"{server.url}/v1/batch",
            headers={
                "Origin": "https://app.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-write-key",
            },
        )
        assert preflight.status_code == 200, server.name
        assert preflight.headers["access-control-allow-origin"] in ("*", "https://app.example"), server.name
        allowed = preflight.headers["access-control-allow-headers"].lower()
        assert "x-write-key" in allowed and "content-type" in allowed, server.name


def test_a_browser_can_read_retry_after(servers: list[Server]) -> None:
    for server in servers:
        response = httpx.post(
            f"{server.url}/v1/batch",
            content=json.dumps(batch([event()])),
            headers={
                "Content-Type": "application/json",
                "X-Write-Key": WRITE_KEY,
                "Origin": "https://app.example",
            },
        )
        assert response.status_code == 200, server.name
        assert "retry-after" in response.headers["access-control-expose-headers"].lower(), server.name


def test_the_batches_are_from_the_sdks() -> None:
    """batches/ is written by the SDKs' own tests (see README), not by hand."""
    js = json.loads((BATCHES / "js-sdk.json").read_text())[0]
    py = json.loads((BATCHES / "py-sdk.json").read_text())[0]
    assert {each["source"] for each in js["events"]} == {"client"}
    assert {each["source"] for each in py["events"]} == {"server"}
    assert {each["session_id"] for each in py["events"]} == {None}
