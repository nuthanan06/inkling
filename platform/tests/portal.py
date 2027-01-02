"""The evals' portal, run for real: its own tests, the hidden ones, and a right fix for each bug."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from evals.cases import CODE, HIDDEN

FIXES = {
    "export": [
        (
            "server/export.py",
            '{**a, "committee": committees[a["committee"]]["name"]}',
            "a",
        ),
    ],
    "slow": [
        (
            "server/delegates.py",
            """    for delegate in delegates:
        # The payment status column.
        payment = db.fetch_one(
            "SELECT status FROM payments WHERE delegate_id = ? ORDER BY created_at DESC LIMIT 1",
            delegate["id"],
        )
        delegate["payment_status"] = payment["status"] if payment else "unpaid"
""",
            """    # The payment status column. The latest payment is read last, so it's the one kept.
    payments = db.fetch_all("SELECT delegate_id, status FROM payments ORDER BY created_at")
    latest = {payment["delegate_id"]: payment["status"] for payment in payments}
    for delegate in delegates:
        delegate["payment_status"] = latest.get(delegate["id"], "unpaid")
""",
        ),
    ],
    "email": [
        (
            "server/emailer.py",
            "range(0, len(recipients) - BATCH_SIZE + 1, BATCH_SIZE)",
            "range(0, len(recipients), BATCH_SIZE)",
        ),
    ],
    "rows": [
        ("server/export.py", '"delegates": "school"', '"delegates": "school, id"'),
        ("server/export.py", '"financial": "name"', '"financial": "name, delegate_id"'),
        (
            "server/paging.py",
            """        rows = db.fetch_all(
            f"SELECT {columns} FROM {view} WHERE {sort} > ? ORDER BY {sort} LIMIT {PAGE}", rows[-1][sort]
        )
""",
            """        last = [rows[-1][column] for column in sort.split(", ")]
        rows = db.fetch_all(
            f"SELECT {columns} FROM {view} WHERE ({sort}) > (?) ORDER BY {sort} LIMIT {PAGE}", last
        )
""",
        ),
    ],
}
"""For each bug, the edits that fix it: the file, what's wrong in it, and what it should say."""


def copy_portal(to: Path, *fixed: str, hidden: str | None = None) -> Path:
    """A copy of the portal with some bugs fixed and, if named, a case's hidden test among its tests."""
    shutil.copytree(CODE, to, ignore=shutil.ignore_patterns("__pycache__"))
    for name in fixed:
        for path, wrong, right in FIXES[name]:
            text = (to / path).read_text()
            assert text.count(wrong) == 1
            (to / path).write_text(text.replace(wrong, right))
    if hidden is not None:
        shutil.copy(HIDDEN / f"test_{hidden}.py", to / "tests" / "test_hidden.py")
    return to


def run_tests(portal: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *(paths or ("tests",))]
    return subprocess.run(command, cwd=portal, capture_output=True, text=True, timeout=60)
