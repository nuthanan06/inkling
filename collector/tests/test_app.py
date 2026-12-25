from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest
from fastapi.testclient import TestClient

from collector import Config, MemoryStore, create_app
from collector.store import Event

CONFIG = Config(write_keys={"wk_test": "demo"})


class BrokenStore(MemoryStore):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.error = error

    async def ready(self) -> bool:
        if self.error:
            raise self.error
        return False


def test_healthz() -> None:
    with TestClient(create_app(CONFIG, MemoryStore())) as client:
        assert client.get("/healthz").json() == {"ok": True}


def test_readyz_when_storage_works() -> None:
    with TestClient(create_app(CONFIG, MemoryStore())) as client:
        response = client.get("/readyz")
    assert (response.status_code, response.json()) == (200, {"ok": True})


@pytest.mark.parametrize("error", [None, ConnectionError("postgres://user:hunter2@db/x")])
def test_readyz_when_storage_doesnt(error: Exception | None, caplog: pytest.LogCaptureFixture) -> None:
    with TestClient(create_app(CONFIG, BrokenStore(error))) as client:
        response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"error": "not_ready", "detail": "storage isn't reachable"}
    assert "hunter2" not in caplog.text


def test_store_is_closed_on_shutdown() -> None:
    closed: list[bool] = []

    class Tracked(MemoryStore):
        async def close(self) -> None:
            closed.append(True)

    with TestClient(create_app(CONFIG, Tracked())):
        assert not closed
    assert closed == [True]


def preflight(client: TestClient, origin: str) -> dict[str, str]:
    response = client.options(
        "/v1/batch",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-write-key",
        },
    )
    return dict(response.headers)


def test_cors_allows_any_origin_by_default() -> None:
    with TestClient(create_app(CONFIG, MemoryStore())) as client:
        headers = preflight(client, "https://anywhere.example")
        assert headers["access-control-allow-origin"] == "*"
        assert "x-write-key" in headers["access-control-allow-headers"].lower()
        exposed = client.get("/healthz", headers={"Origin": "https://anywhere.example"}).headers
        assert exposed["access-control-expose-headers"] == "Retry-After"


def test_cors_with_listed_origins() -> None:
    config = Config(write_keys={"wk_test": "demo"}, allowed_origins=("https://app.example.com",))
    with TestClient(create_app(config, MemoryStore())) as client:
        allowed = preflight(client, "https://app.example.com")
        assert allowed["access-control-allow-origin"] == "https://app.example.com"
        assert "access-control-allow-origin" not in preflight(client, "https://evil.example")


def test_memory_store_keeps_each_event_once_per_app() -> None:
    store = MemoryStore()

    def insert(app: str, events: Sequence[Event]) -> set[str]:
        return asyncio.run(store.insert(app, events))

    assert insert("demo", [{"event_id": "1"}, {"event_id": "2"}]) == {"1", "2"}
    assert insert("demo", [{"event_id": "2"}, {"event_id": "3"}]) == {"3"}
    assert insert("ssicsim", [{"event_id": "1"}]) == {"1"}
    assert [(app, e["event_id"]) for app, e in store.events] == [
        ("demo", "1"),
        ("demo", "2"),
        ("demo", "3"),
        ("ssicsim", "1"),
    ]
