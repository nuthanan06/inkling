"""POST /api/export/<type>: a CSV for the master Google Sheet."""

import csv
import io

from server.db import db
from server.paging import pages
from server.track import track

COLUMNS = {
    "delegates": ["id", "name", "school", "delegation_id", "status"],
    "delegations": ["id", "name", "delegate_count"],
    "assignments": ["delegate_id", "delegate_name", "committee", "character"],
    "financial": ["delegate_id", "name", "fee", "aid", "paid"],
}

# Delegates by school, so that each school's are together in the sheet.
SORT = {"delegates": "school", "delegations": "name", "financial": "name"}


def export(staff, export_type):
    rows = _rows(export_type)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS[export_type])
    writer.writeheader()
    writer.writerows(rows)
    track("csv_exported", user_id=staff["id"], export_type=export_type, row_count=len(rows))
    return out.getvalue()


def _rows(export_type):
    if export_type == "assignments":
        committees = {c["id"]: c for c in db.fetch_all("SELECT id, name FROM committees")}
        rows = []
        for a in db.fetch_all("SELECT delegate_id, delegate_name, committee, character FROM assignments_view"):
            # Committees by id, since they can be renamed now.
            rows.append({**a, "committee": committees[a["committee"]]["name"]})
        return rows
    return list(pages(f"{export_type}_export_view", ", ".join(COLUMNS[export_type]), SORT[export_type]))
