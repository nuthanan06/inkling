"""Google sign-in. Only staff on the allowlist get in."""

from server.db import db
from server.track import track


def sign_in(google_profile):
    email = google_profile.get("email")
    if google_profile.get("error"):
        track("login_failed", reason="oauth_error")
        return None
    staff = db.fetch_one("SELECT id FROM staff WHERE email = ? AND active", email)
    if staff is None:
        track("login_failed", reason="not_allowlisted")
        return None
    track("login_succeeded", user_id=staff["id"], method="google")
    return staff
