"""/api/delegates: every registered delegate, for the delegates table, and removing one."""

from server.db import db


def list_delegates(staff):
    delegates = db.fetch_all(
        "SELECT id, name, school, delegation_id, committee_id, status FROM delegates ORDER BY name"
    )
    for delegate in delegates:
        # The payment status column.
        payment = db.fetch_one(
            "SELECT status FROM payments WHERE delegate_id = ? ORDER BY created_at DESC LIMIT 1",
            delegate["id"],
        )
        delegate["payment_status"] = payment["status"] if payment else "unpaid"
    return delegates


def remove_delegate(staff, delegate_id):
    """DELETE /api/delegates/<delegate_id>"""
    for table in ("assignments", "payments"):
        db.execute(f"DELETE FROM {table} WHERE delegate_id = ?", delegate_id)
    db.execute("DELETE FROM delegates WHERE id = ?", delegate_id)
