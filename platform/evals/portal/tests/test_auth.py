from server.auth import sign_in
from server.db import db


def test_only_active_staff_on_the_list_get_in(events):
    db.execute("INSERT INTO staff (id, email) VALUES (?, ?)", "sec_01", "ana@example.com")
    db.execute("INSERT INTO staff (id, email, active) VALUES (?, ?, ?)", "sec_02", "ben@example.com", 0)

    assert sign_in({"email": "ana@example.com"}) == {"id": "sec_01"}
    assert sign_in({"email": "ben@example.com"}) is None
    assert sign_in({"error": "access_denied"}) is None
    assert events == [
        ("login_succeeded", {"method": "google"}),
        ("login_failed", {"reason": "not_allowlisted"}),
        ("login_failed", {"reason": "oauth_error"}),
    ]
