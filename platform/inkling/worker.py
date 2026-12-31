"""The worker: takes the next pending signal, has the analyst investigate it, and saves what it found.

Whatever goes wrong, the signal doesn't get lost. If the run or the worker crashes, it goes back to
pending. If the worker is killed outright, it can't do that itself, so the next one to look sees that its
heartbeat stopped, and does.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TextIO

import asyncpg
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model

from inkling import harness, signals
from inkling.analyst import at_time, build_investigator
from inkling.outages import PASSING, DatabaseUnavailable, explain
from inkling.signals import Claim
from inkling.store import Store
from inkling.tools import AnalystDeps

LOST = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, DatabaseUnavailable)
"""How a database that went away shows up."""


@dataclass(frozen=True)
class Pace:
    """Seconds between things. Tests go faster."""

    look: float = 5.0  # between looks for a signal, when there was none
    beat: float = 10.0  # between heartbeats; well under signals.GONE_AFTER
    outage: float = 60.0  # before going on after an outage


class LostSignal(Exception):
    """Another worker took the signal over, so this one's run is no longer wanted."""


class Worker:
    def __init__(
        self,
        store: Store,
        deps: AnalystDeps,
        *,
        app: str,
        context: str,
        model: Model,
        max_steps: int,
        pace: Pace | None = None,
        out: TextIO | None = None,
    ) -> None:
        self.store = store
        self.deps = deps
        self.app = app
        self.context = context
        self.model = model
        self.max_steps = max_steps
        self.pace = pace if pace is not None else Pace()
        self.out = out
        self.agent = build_investigator(context, model)

    async def run(self, *, once: bool = False) -> None:
        """Work until cancelled, or with `once`, until no signal is waiting.

        Raises ModelAPIError when the API refuses in a way that waiting won't fix, such as a bad key: every
        signal would fail the same way."""
        self._say(f"Working on {self.app}'s signals. Ctrl-C stops it.")
        while True:
            try:
                for signal_id in await signals.put_back_abandoned(self.store):
                    self._say(f"The worker on signal {signal_id} died, so it was put back.")
                claimed = await signals.claim(self.store, app=self.app)
                if claimed is not None:
                    await self._work_on(claimed)
                elif once:
                    self._say("No signal is waiting.")
                    return
                else:
                    await asyncio.sleep(self.pace.look)
            except LOST as error:
                self._say(f"The database failed: {error}. Going on in {self.pace.outage:g} seconds.")
                await asyncio.sleep(self.pace.outage)
            except PASSING as error:
                self._say(f"{explain(error)} Going on in {self.pace.outage:g} seconds.")
                await asyncio.sleep(self.pace.outage)

    async def _work_on(self, claimed: Claim) -> None:
        """Investigate one signal. However this ends, short of a kill, the signal's status says how."""
        record = None
        try:
            async with self._alive(claimed):
                prompt = at_time(claimed.signal.prompt(), datetime.now(UTC), self.context)
                record = await self.store.start_run(
                    app=self.app,
                    model=self.model.model_name,
                    question=prompt,
                    signal=claimed.signal,
                    signal_id=claimed.id,
                )
                result = await harness.run(
                    self.agent,
                    prompt,
                    self.deps,
                    max_steps=self.max_steps,
                    raise_outages=True,
                    record=record,
                    out=self.out,
                    heading=f"Signal {claimed.id}, run {record.id}",
                )
            if result is None:
                why = f"Run {record.id} stopped without a finding: inkling runs {record.id} shows why."
                if await signals.fail(self.store, claimed, why):
                    self._say(f"Signal {claimed.id} failed. {why}")
                return
            status = await signals.settle(self.store, claimed, result.output)
            if status is None:
                raise LostSignal
            self._say(f"Signal {claimed.id}: {result.output.verdict}, {status.replace('_', ' ')}.")
        except LostSignal:
            self._say(f"Another worker took over signal {claimed.id}, so this run was dropped.")
        except BaseException as error:
            # An API that was down from the start, or a person stopping the worker, isn't the signal's
            # fault, so it doesn't use up a try. A run that got going was paid for, so it does.
            stopped = isinstance(error, asyncio.CancelledError | KeyboardInterrupt)
            outage = isinstance(error, (ModelAPIError, *LOST))
            counts = not stopped and not (outage and (record is None or record.steps == 0))
            why = "The worker was stopped." if stopped else f"{type(error).__name__}: {error}"
            await self._put_back(claimed, why, counts=counts)
            raise

    async def _put_back(self, claimed: Claim, why: str, *, counts: bool) -> None:
        try:
            status = await signals.put_back(self.store, claimed, why, counts=counts)
            if status == "failed":
                self._say(f"Signal {claimed.id} failed {signals.MAX_ATTEMPTS} times, so it was given up on.")
            elif status is not None:
                self._say(f"Signal {claimed.id} was put back.")
        except LOST:
            self._say(f"Signal {claimed.id} couldn't be put back. The next worker will do it.")

    @asynccontextmanager
    async def _alive(self, claimed: Claim) -> AsyncIterator[None]:
        """Send heartbeats while the block runs, and raise LostSignal in it if the signal is taken over."""

        done = asyncio.Event()

        async def beat() -> None:
            while True:
                try:
                    async with asyncio.timeout(self.pace.beat):
                        await done.wait()
                    return
                except TimeoutError:
                    pass
                try:
                    if not await signals.beat(self.store, claimed):
                        raise LostSignal
                except LOST:
                    pass  # if it's really gone, saving the next step stops the run

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(beat())
                yield
                done.set()  # not cancelled: that can drop its connection in the middle of a query
        except BaseExceptionGroup as errors:
            # One of the two failed, and the group cancelled the other: only the first says what happened.
            raise errors.exceptions[0] from None

    def _say(self, text: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {text}", file=self.out or sys.stdout, flush=True)
