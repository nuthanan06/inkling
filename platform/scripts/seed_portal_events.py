"""Two weeks of normal SSICSIM admin portal use, sent to a collector like the SDKs would send it.

Every event and number follows apps/ssicsim.md's "What's normal", so the analyst has real events to answer
questions about. Nothing in it is broken on purpose: planted problems come with the evals.

    uv run python scripts/seed_portal_events.py --write-key wk_local --endpoint http://localhost:8787

The same --seed gives the same events, apart from their IDs and the dates, which end now.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import uuid
from collections.abc import Collection, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib import error, request
from zoneinfo import ZoneInfo

TORONTO = ZoneInfo("America/Toronto")
STAFF = [f"sec_{n:02}" for n in range(1, 9)]
STAFF_WEIGHTS = [5, 4, 2, 2, 1, 1, 1, 1]  # a couple of people do most of the work
COMMITTEES = [f"c_{n}" for n in range(1, 9)]
EXPORT_TYPES = ["delegates", "delegations", "assignments", "financial"]
EXPORT_WEIGHTS = [6, 2, 1, 1]
TEMPLATE_IDS = ["assignment_notice", "logistics_update", "payment_reminder"]
CONTEXT = {"sdk_version": "seed-1", "app_version": "2.3.0"}
VIEWPORT = {"width": 1440, "height": 900}
QUIET_SHARE = 0.35

Event = dict[str, Any]


class Session:
    """One staff member's visit: browser events share a session, server events have none."""

    def __init__(self, rng: random.Random, user: str, start: datetime, delegates: int) -> None:
        self.rng, self.user, self.at, self.delegates = rng, user, start, delegates
        self.id = str(uuid.uuid4())
        self.events: list[Event] = []

    def wait(self, low: float, high: float) -> None:
        self.at += timedelta(seconds=self.rng.uniform(low, high))

    def browser(self, name: str, page: str, **properties: Any) -> None:
        self.events.append(_event(name, "client", self.at, self.user, self.id, page, properties))

    def server(self, name: str, target: tuple[str, str] | None = None, **properties: Any) -> None:
        self.events.append(_event(name, "server", self.at, self.user, None, None, properties, target))

    def visit(self, page: str) -> None:
        self.wait(3, 40)
        self.browser("page_viewed", page)

    def query(self, page: str, query: str, row_count: int, typical_ms: float) -> None:
        self.wait(0.2, 1.5)
        duration = max(80, round(self.rng.lognormvariate(0, 0.35) * typical_ms))
        endpoint = f"/api/{query}"
        if self.rng.random() < 0.005:
            self.browser("api_request_failed", page, endpoint=endpoint, status=self.rng.choice([500, 502]))
            return
        self.browser("query_completed", page, query=query, duration_ms=duration, row_count=row_count)


def _event(
    name: str,
    source: str,
    at: datetime,
    user: str | None,
    session: str | None,
    page: str | None,
    properties: dict[str, Any],
    target: tuple[str, str] | None = None,
) -> Event:
    context = {**CONTEXT, "viewport": VIEWPORT} if source == "client" else dict(CONTEXT)
    return {
        "event_id": str(uuid.uuid4()),
        "name": name,
        "source": source,
        "user_id": user,
        "session_id": session,
        "target_type": target[0] if target else None,
        "target_id": target[1] if target else None,
        "page": page,
        "timestamp": at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "schema_version": 1,
        "context": context,
        "properties": properties,
    }


def portal_events(
    rng: random.Random, *, days: int, now: datetime, quiet_days: Collection[date] = ()
) -> list[Event]:
    """Every event from `days` days of normal use, ending at `now`, in time order. On `quiet_days`,
    such as holidays, about a third as many people sign in."""
    events: list[Event] = []
    email_sends_left = 0
    for day_index in range(days, -1, -1):
        day = (now.astimezone(TORONTO) - timedelta(days=day_index)).date()
        weekday = day.weekday() < 5
        if day.weekday() == 0 or day_index == days:
            email_sends_left = rng.randint(1, 3)  # this week's sends
        delegates = 230 + round(30 * (days - day_index) / max(days, 1))  # late registrations trickle in
        sign_ins = rng.randint(4, 12) if weekday else rng.randint(0, 5)
        if day in quiet_days:
            sign_ins = round(sign_ins * QUIET_SHARE)
        for _ in range(sign_ins):
            hour = rng.uniform(18, 23) if rng.random() < 0.75 else rng.uniform(9, 17.5)
            start = datetime(day.year, day.month, day.day, tzinfo=TORONTO) + timedelta(hours=hour)
            user = rng.choices(STAFF, STAFF_WEIGHTS)[0]
            if rng.random() < 0.05:
                reason = "not_allowlisted" if rng.random() < 0.9 else "oauth_error"
                events.append(_event("login_failed", "server", start, None, None, None, {"reason": reason}))
                start += timedelta(seconds=rng.uniform(20, 120))
            send_email = email_sends_left > 0 and rng.random() < 0.15
            email_sends_left -= send_email
            session = Session(rng, user, start, delegates)
            _work(session, weekday=weekday, send_email=send_email)
            events += [event for event in session.events if event["timestamp"] <= _iso(now)]
    return sorted(events, key=lambda event: event["timestamp"])


def _work(s: Session, *, weekday: bool, send_email: bool) -> None:
    """What one visit does, roughly in the order staff do it."""
    s.browser("page_viewed", "/sign-in")
    s.wait(5, 25)
    s.server("login_succeeded", method="google")
    s.visit("/dashboard")
    s.visit("/delegates")
    s.query("/delegates", "delegates", s.delegates, typical_ms=500)
    for _ in range(s.rng.randint(0, 3)):
        s.wait(5, 60)
        s.browser(
            "delegates_filtered",
            "/delegates",
            filter=s.rng.choice(["status", "committee", "delegation", "search"]),
            result_count=s.rng.randint(1, s.delegates),
        )
    bulk = s.rng.random() < 0.05
    for _ in range(s.rng.randint(10, 30) if bulk else s.rng.randint(0, 3)):
        if bulk:
            s.wait(2, 8)
        else:
            s.wait(20, 120)
        delegate = ("delegate", f"d_{s.rng.randint(1, s.delegates)}")
        s.server("delegate_updated", delegate, fields_changed=s.rng.randint(1, 3), bulk=bulk)
    if s.rng.random() < 0.3:
        export_type = s.rng.choices(EXPORT_TYPES, EXPORT_WEIGHTS)[0]
        rows = {
            "delegates": s.delegates,
            "delegations": 7,
            "assignments": s.delegates,
            "financial": s.delegates,
        }
        s.wait(5, 60)
        s.browser("csv_export_clicked", "/delegates", export_type=export_type)
        s.wait(1, 4)
        s.server("csv_exported", export_type=export_type, row_count=rows[export_type])
    if s.rng.random() < (0.7 if weekday else 0.3):
        s.visit("/assignments")
        s.query("/assignments", "assignments", s.delegates, typical_ms=400)
        for _ in range(s.rng.randint(2, 6)):
            s.wait(30, 180)
            delegate = ("delegate", f"d_{s.rng.randint(1, s.delegates)}")
            s.server(
                "assignment_saved",
                delegate,
                committee_id=s.rng.choice(COMMITTEES),
                character_priority=s.rng.randint(1, 3),
            )
    if s.rng.random() < 0.1:
        s.visit("/committees")
        s.query("/committees", "committees", len(COMMITTEES), typical_ms=200)
        committee = s.rng.choice(COMMITTEES)
        s.visit(f"/committees/{committee}/edit")
        s.wait(30, 200)
        s.server("committee_updated", ("committee", committee), character_count=s.rng.randint(12, 24))
    if send_email:
        s.visit("/emailer")
        s.visit("/emailer/templates")
        s.query("/emailer/templates", "templates", len(TEMPLATE_IDS), typical_ms=200)
        template = s.rng.choice(TEMPLATE_IDS)
        recipients = s.rng.randint(20, s.delegates)
        s.wait(60, 300)
        s.browser("email_send_started", "/emailer", template_id=template, recipient_count=recipients)
        s.wait(5, 30)
        failed = 1 if s.rng.random() < 0.05 else 0
        s.server(
            "email_send_completed", template_id=template, recipient_count=recipients, failed_count=failed
        )


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def batches(events: list[Event], size: int = 100) -> Iterator[list[Event]]:
    for start in range(0, len(events), size):
        yield events[start : start + size]


def send(endpoint: str, write_key: str, events: list[Event]) -> dict[str, Any]:
    body = json.dumps({"sent_at": _iso(datetime.now(UTC)), "events": events}, allow_nan=False).encode()
    req = request.Request(
        f"{endpoint.rstrip('/')}/v1/batch",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-Write-Key": write_key},
    )
    with request.urlopen(req, timeout=30) as response:
        result: dict[str, Any] = json.load(response)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--endpoint", default="http://localhost:8787", help="The collector (default: %(default)s)."
    )
    parser.add_argument("--write-key", required=True, help="A write key the collector maps to ssicsim.")
    parser.add_argument(
        "--days", type=int, default=14, help="How many days back to start (default: %(default)s)."
    )
    parser.add_argument(
        "--seed", type=int, default=1, help="The same seed gives the same events (default: 1)."
    )
    parser.add_argument("--dry-run", action="store_true", help="Count the events by name, and send nothing.")
    args = parser.parse_args()

    events = portal_events(random.Random(args.seed), days=args.days, now=datetime.now(UTC))
    if args.dry_run:
        counts: dict[str, int] = {}
        for event in events:
            counts[event["name"]] = counts.get(event["name"], 0) + 1
        for name, count in sorted(counts.items(), key=lambda item: -item[1]):
            print(f"{count:6,}  {name}")
        print(f"{len(events):6,}  in all, over {args.days} days")
        return 0

    accepted = duplicates = rejected = 0
    try:
        for batch in batches(events):
            result = send(args.endpoint, args.write_key, batch)
            accepted += result["accepted"]
            duplicates += result["duplicates"]
            rejected += len(result["rejected"])
    except error.HTTPError as failure:
        print(
            f"The collector answered {failure.code}: {failure.read().decode(errors='replace')}",
            file=sys.stderr,
        )
        return 1
    except error.URLError as failure:
        print(f"Couldn't reach the collector at {args.endpoint}: {failure.reason}", file=sys.stderr)
        return 1
    print(
        f"Sent {len(events):,} events: {accepted:,} stored, {duplicates:,} duplicates, {rejected:,} rejected."
    )
    return 0 if rejected == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
