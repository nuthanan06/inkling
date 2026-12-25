"""Where accepted events go. The endpoint only talks to the Store interface."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

Event = dict[str, Any]
"""An accepted event: the v1 fields judge() kept, plus its batch's sent_at and the collector's
received_at."""


class StoreUnavailable(Exception):
    """Storage can't be reached right now. The batch gets a 503, so the sender resends it later."""


class Store(Protocol):
    async def open(self) -> None:
        """Called once at startup. Must not fail when storage is down: /readyz reports that."""
        ...

    async def insert(self, app: str, events: Sequence[Event]) -> set[str]:
        """Store the events whose event_id the app hasn't stored yet; return those event_ids.

        Each event_id appears at most once in `events`: the caller counts repeats within a batch
        as duplicates itself. An event that is already stored is left exactly as it was.
        Returns only once the events are durably stored. Raises StoreUnavailable when storage
        can't be reached.
        """
        ...

    async def ready(self) -> bool:
        """Whether insert() would work right now. Backs GET /readyz."""
        ...

    async def close(self) -> None: ...


class MemoryStore:
    """Keeps events in a list. For tests and local runs: everything is lost on restart."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Event]] = []
        self._seen: set[tuple[str, str]] = set()

    async def open(self) -> None:
        pass

    async def insert(self, app: str, events: Sequence[Event]) -> set[str]:
        # No await inside, so no other request can interleave: no lock needed.
        new: set[str] = set()
        for event in events:
            key = (app, event["event_id"])
            if key not in self._seen:
                self._seen.add(key)
                self.events.append((app, event))
                new.add(event["event_id"])
        return new

    async def ready(self) -> bool:
        return True

    async def close(self) -> None:
        pass
