"""Hidden: a long delegates export has every delegate once, with each school's together."""

import csv
import io

from server.db import db
from server.export import export
from tests.conftest import STAFF

SCHOOLS = {"Ashbury": 38, "Birchmount": 35, "Cedarvale": 44, "Danforth": 29, "Eastview": 33, "Fairbank": 67}


def test_a_long_delegates_export_has_every_delegate_once(add_delegates, events):
    ids = add_delegates(sum(SCHOOLS.values()))
    schools = [school for school, size in SCHOOLS.items() for _ in range(size)]
    for delegate, school in zip(ids, schools, strict=True):
        db.execute("UPDATE delegates SET school = ? WHERE id = ?", school, delegate)

    exported = list(csv.DictReader(io.StringIO(export(STAFF, "delegates"))))

    assert sorted(row["id"] for row in exported) == sorted(ids)
    assert [row["school"] for row in exported] == schools
    assert events == [("csv_exported", {"export_type": "delegates", "row_count": len(ids)})]


def test_one_school_can_fill_more_than_a_page(add_delegates):
    ids = add_delegates(230)

    exported = list(csv.DictReader(io.StringIO(export(STAFF, "delegates"))))

    assert sorted(row["id"] for row in exported) == sorted(ids)
