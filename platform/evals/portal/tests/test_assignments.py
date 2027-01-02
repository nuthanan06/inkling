from server.assignments import save_assignment
from server.db import db
from tests.conftest import STAFF


def test_saving_again_replaces_the_assignment(add_delegates, events):
    add_delegates(1)
    db.execute("INSERT INTO committees (id, name) VALUES (?, ?)", "c_1", "War Cabinet")
    for character in ("ch_1", "ch_2"):
        db.execute("INSERT INTO characters (id, committee_id, name) VALUES (?, ?, ?)", character, "c_1", character)

    save_assignment(STAFF, "d_1", "c_1", "ch_1", 2)
    save_assignment(STAFF, "d_1", "c_1", "ch_2", 1)

    assert db.fetch_all("SELECT character_id FROM assignments") == [{"character_id": "ch_2"}]
    assert events[-1] == ("assignment_saved", {"committee_id": "c_1", "character_priority": 1})
