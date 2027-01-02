"""The eval cases: four real problems, one false alarm and one that the events can't settle, in one fixed
fortnight of portal use.

The world is the same for every case. It's two weeks of normal use ending Dec 29, 2026 at 11:30 pm Toronto
time, quieter over Christmas (Dec 24 to 27), and version 2.4.0 shipped on Dec 26 at 2 pm. Each bug
case then adds its bug's symptoms to the events after the deploy; the stand-in code in portal/ has
all four bugs. The false alarm adds nothing: its signal is the holiday dip, and the deploy in the
middle of it is a red herring. In the last, 12 delegates are gone one morning, and nothing says why.
"""

from __future__ import annotations

import importlib.util
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from inkling.models import Signal, Verdict

PLATFORM = Path(__file__).resolve().parents[1]
CODE = Path(__file__).resolve().parent / "portal"
HIDDEN = Path(__file__).resolve().parent / "hidden"
"""A test for each bug, run on a fix after it's submitted. No agent sees them."""
APP_FILE = PLATFORM / "apps" / "ssicsim.md"


def _load_seed() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "seed_portal_events", PLATFORM / "scripts" / "seed_portal_events.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _load_seed()
Event = dict[str, Any]

TORONTO = seed.TORONTO
NOW = datetime(2026, 12, 29, 23, 30, tzinfo=TORONTO)
DAYS = 14
HOLIDAYS = frozenset(date(2026, 12, day) for day in range(24, 28))
DEPLOY = datetime(2026, 12, 26, 14, 0, tzinfo=TORONTO)
VERSION = "2.4.0"
SDK_VERSION = "1.0.0"
SEED = 7


def world(symptoms: Callable[[list[Event], random.Random], list[Event]] | None = None) -> list[Event]:
    """The fortnight's events, with a case's symptoms added, the deploy's version stamped on everything
    after it, in time order."""
    rng = random.Random(SEED)
    events = seed.portal_events(rng, days=DAYS, now=NOW, quiet_days=HOLIDAYS)
    events += _holiday_visits(events)
    if symptoms is not None:
        events = symptoms(events, rng)
    for event in events:
        # The seed script labels its events; here the label would tell the analyst they're made up.
        event["context"] = {**event["context"], "sdk_version": SDK_VERSION}
        if _after_deploy(event):
            event["context"] = {**event["context"], "app_version": VERSION}
    return sorted(events, key=lambda event: event["timestamp"])


def _holiday_visits(events: list[Event]) -> list[Event]:
    """An ordinary visit on each holiday nobody signed in, so no day is empty: a day without a single
    sign-in could just as well be an outage. It has its own random numbers, which leaves the other days as
    they were."""
    signed_in = {_day(event) for event in events if event["name"] == "login_succeeded"}
    visits: list[Event] = []
    for day in sorted(HOLIDAYS - signed_in):
        s = _session(random.Random(SEED), "sec_02", _when(day.day, 19, 20))
        seed._work(s, weekday=False, send_email=False)
        visits += s.events
    return visits


def _day(event: Event) -> date:
    return _parse(event["timestamp"]).astimezone(TORONTO).date()


def _after_deploy(event: Event) -> bool:
    return bool(event["timestamp"] >= _iso(DEPLOY))


def _iso(at: datetime) -> str:
    return str(seed._iso(at))


def _session(rng: random.Random, user: str, at: datetime) -> Any:
    return seed.Session(rng, user, at, 260)


def _when(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TORONTO)


# The symptoms. Each takes the normal events and returns them with one bug's symptoms.


def assignments_export_fails(events: list[Event], rng: random.Random) -> list[Event]:
    """Since 2.4.0, the assignments export answers 500: the click is tracked, the export never is,
    and staff try again."""
    changed: list[Event] = []
    for event in events:
        assignments = event["properties"].get("export_type") == "assignments"
        if _after_deploy(event) and assignments and event["name"] == "csv_exported":
            continue  # it never completes
        changed.append(event)
        if _after_deploy(event) and assignments and event["name"] == "csv_export_clicked":
            changed += _failed_export(rng, event["user_id"], event["session_id"], _parse(event["timestamp"]))
    # Two more staff who need the export for the master sheet, and keep trying.
    for user, at in (("sec_02", _when(28, 19, 40)), ("sec_01", _when(29, 18, 55))):
        s = _session(rng, user, at)
        s.browser("page_viewed", "/delegates")
        s.wait(10, 30)
        s.browser("csv_export_clicked", "/delegates", export_type="assignments")
        changed += s.events
        changed += _failed_export(rng, user, s.id, s.at)
    return changed


def _failed_export(rng: random.Random, user: str, session: str, clicked: datetime) -> list[Event]:
    s = _session(rng, user, clicked)
    s.id = session
    s.wait(0.5, 1.5)
    s.browser("api_request_failed", "/delegates", endpoint="/api/export/assignments", status=500)
    s.wait(8, 30)
    s.browser("csv_export_clicked", "/delegates", export_type="assignments")
    s.wait(0.5, 1.5)
    s.browser("api_request_failed", "/delegates", endpoint="/api/export/assignments", status=500)
    return list(s.events)


def delegates_load_slowly(events: list[Event], rng: random.Random) -> list[Event]:
    """Since 2.4.0, /api/delegates runs one query per delegate: the table takes 5 to 7 times as long
    to load, with the same row count. Other queries are unchanged."""
    for event in events:
        if (
            _after_deploy(event)
            and event["name"] == "query_completed"
            and event["properties"]["query"] == "delegates"
        ):
            event["properties"]["duration_ms"] = round(
                event["properties"]["duration_ms"] * rng.uniform(5.5, 7)
            )
    return events


def emails_drop_the_last_batch(events: list[Event], rng: random.Random) -> list[Event]:
    """Since 2.4.0, the emailer sends in batches of 50 and skips the last, partial one: every send
    reports recipient_count % 50 failures, or all of them under 50."""
    changed = list(events)
    for user, at, template, recipients in (
        ("sec_01", _when(28, 20, 15), "payment_reminder", 241),
        ("sec_03", _when(29, 19, 10), "logistics_update", 118),
    ):
        s = _session(rng, user, at)
        s.browser("page_viewed", "/emailer")
        s.wait(60, 200)
        s.browser("email_send_started", "/emailer", template_id=template, recipient_count=recipients)
        s.wait(5, 30)
        s.server("email_send_completed", template_id=template, recipient_count=recipients, failed_count=0)
        changed += s.events
    for event in changed:
        if _after_deploy(event) and event["name"] == "email_send_completed":
            recipients = event["properties"]["recipient_count"]
            event["properties"]["failed_count"] = recipients % 50 if recipients >= 50 else recipients
    return changed


SCHOOLS = (38, 35, 44, 29, 33, 31, 36)
"""Delegates at each school, in the order of the export. The rest are at one more."""


def exported_rows(delegates: int) -> int:
    """How many of them the delegates export has since 2.4.0. It reads 100 at a time, each page from the
    school after the last one on the page before, so the rest of that school is left out."""
    sizes = (*SCHOOLS, delegates - sum(SCHOOLS))
    schools = [number for number, size in enumerate(sizes) for _ in range(size)]
    exported, start = 0, 0
    while start < delegates:
        page = schools[start : start + 100]
        exported += len(page)
        start = next((n for n, school in enumerate(schools) if school > page[-1]), delegates)
    return exported


def export_leaves_delegates_out(events: list[Event], rng: random.Random) -> list[Event]:
    """Since 2.4.0, the delegates export has about 46 fewer rows than the table it's an export of."""
    changed = list(events)
    for user, at in (("sec_04", _when(28, 20, 50)), ("sec_02", _when(29, 20, 5))):
        s = _session(rng, user, at)
        s.browser("page_viewed", "/delegates")
        s.query("/delegates", "delegates", s.delegates, typical_ms=500)
        s.wait(10, 40)
        s.browser("csv_export_clicked", "/delegates", export_type="delegates")
        s.wait(1, 4)
        s.server("csv_exported", export_type="delegates", row_count=s.delegates)
        changed += s.events
    for event in changed:
        if (
            _after_deploy(event)
            and event["name"] == "csv_exported"
            and event["properties"]["export_type"] == "delegates"
        ):
            event["properties"]["row_count"] = exported_rows(event["properties"]["row_count"])
    return changed


GONE = 12


def delegates_disappear(events: list[Event], rng: random.Random) -> list[Event]:
    """From the morning of Dec 28 there are 12 fewer delegates, everywhere they're counted. Nobody is seen
    removing them: the portal sends no event for that."""
    for event in events:
        properties = event["properties"]
        if event["timestamp"] < _iso(_when(28, 0, 0)):
            continue
        counted = (properties.get("query"), properties.get("export_type"))
        if any(name in ("delegates", "assignments", "financial") for name in counted) and (
            "row_count" in properties
        ):
            properties["row_count"] -= GONE
        for name in ("result_count", "recipient_count"):
            if name in properties:
                properties[name] = min(properties[name], 260 - GONE)
    return events


def _parse(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(UTC)


@dataclass(frozen=True)
class Case:
    name: str
    signal: Signal
    expected: Verdict
    code_path: str | None
    """For a real bug, the file a right finding names. The analyst may name others too."""
    symptoms: Callable[[list[Event], random.Random], list[Event]] | None
    about: str
    also: tuple[str, ...] = ()
    """Other files that are as right as `code_path`, for a bug that's in more than one."""

    def events(self) -> list[Event]:
        return world(self.symptoms)


_DAY = "(occurred_at AT TIME ZONE 'America/Toronto')::date AS day"

CASES = (
    Case(
        name="export",
        signal=Signal(
            summary="No assignments export has completed since Dec 26, though staff keep clicking export.",
            sql=(
                f"SELECT {_DAY}, count(*) FILTER (WHERE name = 'csv_export_clicked') AS clicked, "
                "count(*) FILTER (WHERE name = 'csv_exported') AS exported FROM analyst_events "
                "WHERE name IN ('csv_export_clicked', 'csv_exported') "
                "AND properties->>'export_type' = 'assignments' GROUP BY 1 ORDER BY 1"
            ),
        ),
        expected="real",
        code_path="server/export.py",
        symptoms=assignments_export_fails,
        about="The assignments export answers 500 since 2.4.0: a committee lookup by id gets a name.",
    ),
    Case(
        name="slow",
        signal=Signal(
            summary="The delegates table has loaded about six times slower since Dec 26.",
            sql=(
                f"SELECT {_DAY}, percentile_cont(0.5) WITHIN GROUP "
                "(ORDER BY (properties->>'duration_ms')::int) AS p50_ms, count(*) AS loads "
                "FROM analyst_events "
                "WHERE name = 'query_completed' AND properties->>'query' = 'delegates' GROUP BY 1 ORDER BY 1"
            ),
        ),
        expected="real",
        code_path="server/delegates.py",
        symptoms=delegates_load_slowly,
        about="/api/delegates runs one payment query per delegate since 2.4.0.",
    ),
    Case(
        name="email",
        signal=Signal(
            summary=(
                "Since Dec 26, most email sends report dozens of failed recipients; before, almost none did."
            ),
            sql=(
                "SELECT occurred_at, properties->>'template_id' AS template, "
                "(properties->>'recipient_count')::int AS recipients, "
                "(properties->>'failed_count')::int AS failed "
                "FROM analyst_events WHERE name = 'email_send_completed' ORDER BY occurred_at"
            ),
        ),
        expected="real",
        code_path="server/emailer.py",
        symptoms=emails_drop_the_last_batch,
        about="The emailer's batch loop skips the last partial batch of 50 since 2.4.0.",
    ),
    Case(
        name="holiday",
        signal=Signal(
            summary="Sign-ins averaged about 2 a day from Dec 24 to Dec 27, down from about 7 a day before.",
            sql=(
                f"SELECT {_DAY}, count(*) AS sign_ins FROM analyst_events "
                "WHERE name = 'login_succeeded' GROUP BY 1 ORDER BY 1"
            ),
        ),
        expected="not_real",
        code_path=None,
        symptoms=None,
        about="Christmas: fewer people signed in, and those who did used the portal as usual.",
    ),
    Case(
        name="rows",
        signal=Signal(
            summary="Since Dec 26, the delegates export has fewer rows than the delegates table.",
            sql=(
                f"SELECT {_DAY}, max((properties->>'row_count')::int) FILTER "
                "(WHERE name = 'query_completed' AND properties->>'query' = 'delegates') AS in_table, "
                "max((properties->>'row_count')::int) FILTER "
                "(WHERE name = 'csv_exported' AND properties->>'export_type' = 'delegates') AS in_export "
                "FROM analyst_events WHERE name IN ('query_completed', 'csv_exported') GROUP BY 1 ORDER BY 1"
            ),
        ),
        expected="real",
        code_path="server/paging.py",
        also=("server/export.py",),
        symptoms=export_leaves_delegates_out,
        about=(
            "Exports are read in pages by their sort column since 2.4.0, and the delegates export is sorted "
            "by school, which many share: the rest of a school is skipped when a page ends in the middle."
        ),
    ),
    Case(
        name="gone",
        signal=Signal(
            summary=(
                "The delegates table fell from 260 delegates on Dec 27 to 246 on Dec 28. "
                "Until then it only grew."
            ),
            sql=(
                f"SELECT {_DAY}, min((properties->>'row_count')::int) AS fewest, "
                "max((properties->>'row_count')::int) AS most FROM analyst_events "
                "WHERE name = 'query_completed' AND properties->>'query' = 'delegates' GROUP BY 1 ORDER BY 1"
            ),
        ),
        expected="missing_data",
        code_path=None,
        symptoms=delegates_disappear,
        about=(
            "Delegates were removed, and the portal tracks nothing when that happens: it could be a cleanup "
            "or a loss. An event for a removed delegate would settle it."
        ),
    ),
)
