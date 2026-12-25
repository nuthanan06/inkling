from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from collector import Config, MemoryStore, Store, create_app

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "web-analytics-sdk" / "schema"
WRITE_KEY = "wk_test"
SENT_AT = "2026-12-22T14:02:15Z"


def _contract_validator(ref: str) -> Draft202012Validator:
    """A validator for one definition in the real JSON Schema files."""
    resources = []
    for path in SCHEMA_DIR.glob("*.schema.json"):
        schema = json.loads(path.read_text())
        resources.append((schema["$id"], Resource.from_contents(schema)))
    base = "https://github.com/nuthanan06/web-analytics-sdk/schema/"
    return Draft202012Validator(
        {"$ref": base + ref},
        registry=Registry().with_resources(resources),
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )


EVENT = _contract_validator("event.schema.json")
BATCH_RESPONSE = _contract_validator("collector.schema.json#/$defs/BatchResponse")


def make_event(**overrides: Any) -> dict[str, Any]:
    """A valid browser event; pass fields to override them."""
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
        "context": {
            "sdk_version": "1.0.0",
            "app_version": "1.4.2",
            "viewport": {"width": 1440, "height": 900},
        },
        "properties": {"row_count": 42, "format": "csv"},
    }
    event.update(overrides)
    return event


def make_batch(events: Any, **overrides: Any) -> dict[str, Any]:
    return {"sent_at": SENT_AT, "events_dropped": 0, "events": events, **overrides}


Post = Callable[..., httpx.Response]


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def make_client(store: MemoryStore) -> Iterator[Callable[..., TestClient]]:
    clients: list[TestClient] = []

    def build(config: Config | None = None, store_: Store | None = None) -> TestClient:
        config = config or Config(write_keys={WRITE_KEY: "demo", "wk_other": "ssicsim"})
        client = TestClient(create_app(config, store_ or store), raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


def poster(client: TestClient) -> Post:
    def post(body: Any, *, key: str | None = WRITE_KEY, **headers: str) -> httpx.Response:
        all_headers = {"Content-Type": "application/json", **headers}
        if key is not None:
            all_headers["X-Write-Key"] = key
        content = body if isinstance(body, bytes | str) else json.dumps(body)
        response: httpx.Response = client.post("/v1/batch", content=content, headers=all_headers)
        return response

    return post


@pytest.fixture
def post(client: TestClient) -> Post:
    return poster(client)
