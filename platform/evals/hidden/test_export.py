"""Hidden: the assignments export works, and names committees as they're called now."""

import csv
import io

from server.db import db
from server.export import export
from tests.conftest import STAFF


def test_the_assignments_export_names_each_committee(add_delegates, events):
    add_delegates(3)
    for number, committee in enumerate(("War Cabinet", "Senate"), 1):
        db.execute("INSERT INTO committees (id, name) VALUES (?, ?)", f"c_{number}", committee)
        db.execute(
            "INSERT INTO characters (id, committee_id, name) VALUES (?, ?, ?)", f"ch_{number}", f"c_{number}", "Chair"
        )
    for delegate, number in (("d_1", 1), ("d_2", 2), ("d_3", 1)):
        db.execute("INSERT INTO assignments VALUES (?, ?, ?)", delegate, f"c_{number}", f"ch_{number}")
    db.execute("UPDATE committees SET name = ? WHERE id = ?", "The Senate", "c_2")

    exported = list(csv.DictReader(io.StringIO(export(STAFF, "assignments"))))

    assert exported == [
        {"delegate_id": "d_1", "delegate_name": "Delegate 001", "committee": "War Cabinet", "character": "Chair"},
        {"delegate_id": "d_2", "delegate_name": "Delegate 002", "committee": "The Senate", "character": "Chair"},
        {"delegate_id": "d_3", "delegate_name": "Delegate 003", "committee": "War Cabinet", "character": "Chair"},
    ]
    assert events == [("csv_exported", {"export_type": "assignments", "row_count": 3})]
