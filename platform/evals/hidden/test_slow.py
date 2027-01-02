"""Hidden: the delegates table takes a few queries however many delegates there are, and is still right."""

from server.db import db
from server.delegates import list_delegates
from tests.conftest import STAFF


def test_more_delegates_dont_mean_more_queries(add_delegates):
    ids = add_delegates(60)
    for number, delegate in enumerate(ids):
        if number % 3:
            db.execute(
                "INSERT INTO payments (delegate_id, status, created_at) VALUES (?, ?, ?)", delegate, "pending", "2026-12-01"
            )
        if number % 3 == 2:
            db.execute(
                "INSERT INTO payments (delegate_id, status, created_at) VALUES (?, ?, ?)", delegate, "paid", "2026-12-02"
            )
    queries = []
    db.connection.set_trace_callback(queries.append)

    delegates = list_delegates(STAFF)

    db.connection.set_trace_callback(None)
    assert [d["id"] for d in delegates] == ids
    assert [d["payment_status"] for d in delegates] == ["unpaid", "pending", "paid"] * 20
    assert len(queries) <= 5
