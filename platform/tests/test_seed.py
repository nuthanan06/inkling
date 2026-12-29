"""The seed script's events: valid for the contract, and exactly the events apps/ssicsim.md describes."""

from __future__ import annotations

import importlib.util
import json
import random
import re
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT.parent / "web-analytics-sdk" / "schema" / "event.schema.json"
NOW = datetime(2026, 12, 28, 23, 0, tzinfo=UTC)


def _seed_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "seed_portal_events", ROOT / "scripts" / "seed_portal_events.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _seed_script()
EVENTS = seed.portal_events(random.Random(1), days=14, now=NOW)


def test_every_event_is_valid_for_the_contract() -> None:
    validator = Draft202012Validator(
        json.loads(SCHEMA.read_text()), format_checker=Draft202012Validator.FORMAT_CHECKER
    )

    problems = [error.message for event in EVENTS for error in validator.iter_errors(event)]

    assert problems == []


def test_the_events_are_the_ones_the_app_file_lists() -> None:
    listed = set(
        re.findall(
            r"^\| `([a-z_]+)` \| (?:browser|server) \|", (ROOT / "apps" / "ssicsim.md").read_text(), re.M
        )
    )

    sent = {event["name"] for event in EVENTS}

    # Check-in only happens on the conference weekend, which isn't in a normal fortnight.
    assert sent == listed - {"delegate_checked_in"}


def test_the_events_are_in_time_order_and_none_are_in_the_future() -> None:
    times = [event["timestamp"] for event in EVENTS]

    assert times == sorted(times)
    assert times[-1] <= NOW.isoformat().replace("+00:00", "Z")


def test_the_same_seed_gives_the_same_events() -> None:
    again = seed.portal_events(random.Random(1), days=14, now=NOW)

    def strip(events: list[dict[str, object]]) -> list[tuple[object, ...]]:
        return [(e["name"], e["timestamp"], e["user_id"], json.dumps(e["properties"])) for e in events]

    assert strip(again) == strip(EVENTS)


def test_batches_hold_at_most_100_events() -> None:
    sizes = [len(batch) for batch in seed.batches(EVENTS)]

    assert max(sizes) == 100
    assert sum(sizes) == len(EVENTS)
