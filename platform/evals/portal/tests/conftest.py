"""Each test gets an empty database, and the events and mail it would have sent."""

import sys
import types

import pytest

# The SDK isn't needed here: events are recorded instead of sent.
sdk = types.ModuleType("inkling_sdk")
sdk.Client = lambda **options: types.SimpleNamespace(track=lambda *args, **kwargs: None)
sys.modules.setdefault("inkling_sdk", sdk)

from server import mail, track  # noqa: E402
from server.db import db  # noqa: E402

STAFF = {"id": "sec_01"}


@pytest.fixture(autouse=True)
def database():
    db.connect(":memory:")
    yield db
    db.connection.close()


@pytest.fixture
def events(monkeypatch):
    """Every event tracked, as (name, properties)."""
    sent = []

    def record(name, user_id=None, target=None, properties=None):
        sent.append((name, properties))

    monkeypatch.setattr(track, "client", types.SimpleNamespace(track=record))
    return sent


@pytest.fixture
def outbox(monkeypatch):
    """Every request to the mail provider, which accepts them all."""
    requests = []

    def post(path, body):
        requests.append(body)
        return {"accepted": len(body["to"])}

    monkeypatch.setattr(mail, "post", post)
    return requests


@pytest.fixture
def add_delegates():
    """Add delegates d_1 to d_<count>, and return their ids."""

    def add(count):
        ids = [f"d_{number}" for number in range(1, count + 1)]
        for delegate in ids:
            db.execute(
                "INSERT INTO delegates (id, name, email, school, fee) VALUES (?, ?, ?, ?, ?)",
                delegate,
                f"Delegate {delegate[2:].zfill(3)}",
                f"{delegate}@example.com",
                "Northview",
                90,
            )
        return ids

    return add
