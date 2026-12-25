"""Whatever arrives, POST /v1/batch answers with a contract status, never a 500.

Hypothesis generates bodies from random bytes, random JSON, and valid batches with damage done
to them. A 200 must match collector.schema.json and count every event exactly once.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from .conftest import BATCH_RESPONSE, make_batch, make_event, poster

FUZZ = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])

# Every code point, surrogates and NUL included: valid JSON can carry them as \u escapes.
_text = st.text(st.characters(exclude_categories=()), max_size=40)
_scalars = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**70), max_value=2**70)
    | st.floats(allow_nan=True, allow_infinity=True)
    | _text
)
_json = st.recursive(
    _scalars,
    lambda children: st.lists(children, max_size=5) | st.dictionaries(_text, children, max_size=5),
    max_leaves=30,
)


def check(client: TestClient, body: bytes | str, sent: int | None = None) -> None:
    response = poster(client)(body)
    assert response.status_code in (200, 400, 413), response.text
    if response.status_code != 200:
        assert set(response.json()) == {"error", "detail"}
        return
    result: dict[str, Any] = response.json()
    BATCH_RESPONSE.validate(result)
    if sent is not None:
        assert result["accepted"] + result["duplicates"] + len(result["rejected"]) == sent


def test_random_bytes(client: TestClient) -> None:
    @FUZZ
    @given(st.binary(max_size=2000))
    def run(body: bytes) -> None:
        check(client, body)

    run()


def test_random_json_as_the_body(client: TestClient) -> None:
    @FUZZ
    @given(_json)
    def run(value: Any) -> None:
        check(client, json.dumps(value))

    run()


def test_random_json_as_events(client: TestClient) -> None:
    @FUZZ
    @given(st.lists(_json, min_size=1, max_size=10))
    def run(events: list[Any]) -> None:
        check(client, json.dumps(make_batch(events)), sent=len(events))

    run()


def test_valid_events_with_fields_replaced_by_random_json(client: TestClient) -> None:
    fields = st.sampled_from([*make_event(), "context", "properties", "extra"])
    changes = st.dictionaries(fields, _json, min_size=1, max_size=4)

    @FUZZ
    @given(st.lists(changes, min_size=1, max_size=10), st.dictionaries(_text, _json, max_size=4))
    def run(changed: list[dict[str, Any]], properties: dict[str, Any]) -> None:
        events = [make_event(**change) for change in changed]
        events.append(make_event(properties=properties))
        check(client, json.dumps(make_batch(events)), sent=len(events))

    run()


def test_valid_batches_with_bytes_damaged(client: TestClient) -> None:
    @FUZZ
    @given(st.data())
    def run(data: st.DataObject) -> None:
        body = bytearray(json.dumps(make_batch([make_event(), make_event()])).encode())
        for _ in range(data.draw(st.integers(1, 5))):
            at = data.draw(st.integers(0, len(body) - 1))
            action = data.draw(st.sampled_from(["flip", "delete", "insert"]))
            if action == "flip":
                body[at] = data.draw(st.integers(0, 255))
            elif action == "delete":
                del body[at]
            else:
                body[at:at] = data.draw(st.binary(min_size=1, max_size=8))
        check(client, bytes(body))

    run()
