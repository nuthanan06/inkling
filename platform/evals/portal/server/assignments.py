"""PUT /api/assignments/<delegate_id>: give a delegate a committee and a character."""

from server.db import db
from server.track import track


def save_assignment(staff, delegate_id, committee_id, character_id, priority):
    db.execute(
        "INSERT INTO assignments (delegate_id, committee_id, character_id) VALUES (?, ?, ?) "
        "ON CONFLICT (delegate_id) DO UPDATE SET committee_id = excluded.committee_id, "
        "character_id = excluded.character_id",
        delegate_id,
        committee_id,
        character_id,
    )
    track(
        "assignment_saved",
        user_id=staff["id"],
        target=("delegate", delegate_id),
        committee_id=committee_id,
        character_priority=priority,
    )
