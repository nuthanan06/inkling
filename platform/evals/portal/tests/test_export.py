import csv
import io

from server.db import db
from server.export import export
from tests.conftest import STAFF


def rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def test_the_delegates_export_has_every_delegate(add_delegates, events):
    add_delegates(2)

    exported = rows(export(STAFF, "delegates"))

    assert [row["id"] for row in exported] == ["d_1", "d_2"]
    assert events == [("csv_exported", {"export_type": "delegates", "row_count": 2})]


def test_the_financial_export_counts_only_what_was_paid(add_delegates):
    add_delegates(1)
    for status, amount in (("paid", 50), ("refunded", 20), ("paid", 15)):
        db.execute(
            "INSERT INTO payments (delegate_id, status, amount, created_at) VALUES (?, ?, ?, ?)",
            "d_1",
            status,
            amount,
            "2026-12-01",
        )

    assert rows(export(STAFF, "financial")) == [
        {"delegate_id": "d_1", "name": "Delegate 001", "fee": "90", "aid": "0", "paid": "65"}
    ]
