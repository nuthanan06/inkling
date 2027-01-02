from server.db import db
from server.delegates import list_delegates, remove_delegate
from tests.conftest import STAFF


def test_each_delegate_has_the_status_of_their_latest_payment(add_delegates):
    add_delegates(3)
    for delegate, status, day in (("d_1", "pending", "2026-12-01"), ("d_1", "paid", "2026-12-04"), ("d_2", "refunded", "2026-12-02")):
        db.execute("INSERT INTO payments (delegate_id, status, created_at) VALUES (?, ?, ?)", delegate, status, day)

    delegates = list_delegates(STAFF)

    assert [d["payment_status"] for d in delegates] == ["paid", "refunded", "unpaid"]
    assert [d["name"] for d in delegates] == ["Delegate 001", "Delegate 002", "Delegate 003"]


def test_a_removed_delegate_is_gone_and_the_rest_arent(add_delegates):
    add_delegates(2)
    db.execute("INSERT INTO payments (delegate_id, status, created_at) VALUES (?, ?, ?)", "d_1", "paid", "2026-12-01")

    remove_delegate(STAFF, "d_1")

    assert [d["id"] for d in list_delegates(STAFF)] == ["d_2"]
