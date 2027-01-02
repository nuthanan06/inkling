"""The worker: takes the next pending signal, has the analyst investigate it, and saves what it found. Given
the app's repository, it also has the coding agent fix each approved finding, and given a GitHub token, it
opens a draft pull request with each fix.

Whatever goes wrong, the signal doesn't get lost. If the run or the worker crashes, it goes back to
waiting. If the worker is killed outright, it can't do that itself, so the next one to look sees that its
heartbeat stopped, and does.
"""

from __future__ import annotations

import asyncio
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TextIO

import asyncpg
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model

from inkling import harness, signals
from inkling.analyst import at_time, build_investigator
from inkling.coding import write_fix
from inkling.models import Fix
from inkling.outages import PASSING, DatabaseUnavailable, explain
from inkling.pull_request import Approved, GitHub, NotOpened, open_draft
from inkling.repo import AppRepo, RepoUnusable
from inkling.sandbox import SandboxUnavailable
from inkling.signals import Claim, Stage
from inkling.store import RunRecord, Store
from inkling.tools import AnalystDeps

LOST = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, DatabaseUnavailable)
"""How a database that went away shows up."""


@dataclass(frozen=True)
class Pace:
    """Seconds between things. Tests go faster."""

    look: float = 5.0  # between looks for a signal, when there was none
    beat: float = 10.0  # between heartbeats; well under signals.GONE_AFTER
    outage: float = 60.0  # before going on after an outage


CANT_TEST = (SandboxUnavailable, RepoUnusable)
"""Docker or the app's repository can't be used, so no fix can be tested."""


class LostSignal(Exception):
    """Another worker took the signal over, so this one's run is no longer wanted."""


class Job(ABC):
    """One stage's work on a signal."""

    stage: Stage

    def __init__(self, store: Store) -> None:
        self.store = store
        self.record: RunRecord | None = None

    @abstractmethod
    async def work(self, claimed: Claim, out: TextIO | None) -> Callable[[], Awaitable[str | None]] | str:
        """Do it. Returns how to save the result, or why there is none."""


class AgentJob(Job):
    """A stage an agent does."""

    def __init__(self, store: Store, *, app: str, context: str, model: Model, max_steps: int) -> None:
        super().__init__(store)
        self.app = app
        self.context = context
        self.model = model
        self.max_steps = max_steps

    async def start(self, claimed: Claim, prompt: str) -> RunRecord:
        self.record = await self.store.start_run(
            app=self.app,
            model=self.model.model_name,
            question=prompt,
            signal=claimed.signal,
            signal_id=claimed.id,
            kind="fix" if self.stage is signals.FIX else "investigate",
        )
        return self.record


class Investigate(AgentJob):
    """The analyst, on a pending signal."""

    stage = signals.INVESTIGATE

    def __init__(
        self, store: Store, deps: AnalystDeps, *, app: str, context: str, model: Model, max_steps: int
    ) -> None:
        super().__init__(store, app=app, context=context, model=model, max_steps=max_steps)
        self.deps = deps
        self.agent = build_investigator(context, model)

    async def work(self, claimed: Claim, out: TextIO | None) -> Callable[[], Awaitable[str | None]] | str:
        prompt = at_time(claimed.signal.prompt(), datetime.now(UTC), self.context)
        record = await self.start(claimed, prompt)
        result = await harness.run(
            self.agent,
            prompt,
            self.deps,
            max_steps=self.max_steps,
            raise_outages=True,
            record=record,
            out=out,
            heading=f"Signal {claimed.id}, run {record.id}",
        )
        if result is None:
            return f"Run {record.id} stopped without a finding: inkling runs {record.id} shows why."
        finding = result.output
        return lambda: signals.settle(self.store, claimed, finding)


class WriteFix(AgentJob):
    """The coding agent, on an approved finding."""

    stage = signals.FIX

    def __init__(
        self, store: Store, repo: AppRepo, *, app: str, context: str, model: Model, max_steps: int
    ) -> None:
        super().__init__(store, app=app, context=context, model=model, max_steps=max_steps)
        self.repo = repo

    async def work(self, claimed: Claim, out: TextIO | None) -> Callable[[], Awaitable[str | None]] | str:
        assert claimed.finding is not None
        patch = await write_fix(
            self.repo,
            claimed.signal,
            claimed.finding,
            app=self.context,
            model=self.model,
            max_steps=self.max_steps,
            start=lambda prompt: self.start(claimed, prompt),
            out=out,
            heading=f"Fix for signal {claimed.id}",
        )
        assert self.record is not None
        run_id = self.record.id
        if isinstance(patch, str):
            return f"{patch} Every step: inkling runs {run_id}"
        return lambda: signals.settle_fix(self.store, claimed, patch, run_id=run_id)


class OpenPr(Job):
    """A draft pull request for a fix. No agent, so no model and nothing to pay."""

    stage = signals.OPEN_PR

    def __init__(self, store: Store, repo: AppRepo, github: GitHub) -> None:
        super().__init__(store)
        self.repo = repo
        self.github = github

    async def work(self, claimed: Claim, out: TextIO | None) -> Callable[[], Awaitable[str | None]] | str:
        row, fix = await signals.get(self.store, claimed.id), await signals.newest_fix(self.store, claimed.id)
        # Only a fix whose tests passed is ever saved, and only an approved finding gets one.
        assert row is not None and fix is not None and claimed.finding is not None
        approved = Approved(
            signal_id=claimed.id,
            added_at=row["created_at"],
            finding=claimed.finding,
            fix=Fix.model_validate(fix["fix"]),
            base=fix["base_commit"],
            diff=fix["diff"],
            test_output=fix["test_output"],
            fixed_at=fix["created_at"],
        )
        try:
            url = await open_draft(approved, self.repo, self.github)
        except NotOpened as error:
            return str(error)
        print(f"Draft PR for signal {claimed.id}: {url}", file=out or sys.stdout, flush=True)
        return lambda: signals.settle_pr(self.store, claimed, url)


class Worker:
    def __init__(
        self,
        store: Store,
        jobs: Sequence[Job],
        *,
        app: str,
        pace: Pace | None = None,
        out: TextIO | None = None,
    ) -> None:
        self.store = store
        self.jobs = jobs
        self.app = app
        self.pace = pace if pace is not None else Pace()
        self.out = out

    async def run(self, *, once: bool = False) -> None:
        """Work until cancelled, or with `once`, until no signal is waiting.

        Raises ModelAPIError when the API refuses in a way that waiting won't fix, such as a bad key: every
        signal would fail the same way. With `once`, it also raises when fixes can't be tested."""
        self._say(f"Working on {self.app}'s signals. Ctrl-C stops it.")
        while True:
            try:
                for signal_id in await signals.put_back_abandoned(self.store):
                    self._say(f"The worker on signal {signal_id} died, so it was put back.")
                if await self._next():
                    continue
                if once:
                    self._say("No signal is waiting.")
                    return
                await asyncio.sleep(self.pace.look)
            except LOST as error:
                self._say(f"The database failed: {error}. Going on in {self.pace.outage:g} seconds.")
                await asyncio.sleep(self.pace.outage)
            except PASSING as error:
                self._say(f"{explain(error)} Going on in {self.pace.outage:g} seconds.")
                await asyncio.sleep(self.pace.outage)
            except CANT_TEST as error:
                if once:
                    raise
                self._say(f"{error} Going on in {self.pace.outage:g} seconds.")
                await asyncio.sleep(self.pace.outage)

    async def _next(self) -> bool:
        """Work on the next signal, if there is one."""
        for job in self.jobs:
            claimed = await signals.claim(self.store, app=self.app, stage=job.stage)
            if claimed is not None:
                await self.work_on(job, claimed)
                return True
        return False

    async def work_on(self, job: Job, claimed: Claim) -> bool:
        """Do one job on one signal, and say whether it got its answer. However this ends, short of a kill,
        the signal's status says how."""
        job.record = None
        try:
            async with self._alive(claimed):
                save = await job.work(claimed, self.out)
            if isinstance(save, str):
                if await signals.fail(self.store, claimed, save):
                    self._say(f"Signal {claimed.id} failed. {save}")
                return False
            status = await save()
            if status is None:
                raise LostSignal
            self._say(f"Signal {claimed.id}: {status.replace('_', ' ')}.")
            return True
        except LostSignal:
            self._say(f"Another worker took over signal {claimed.id}, so this run was dropped.")
            return False
        except BaseException as error:
            # An outage before the first step, or a person stopping the worker, isn't the signal's fault, so
            # it doesn't use up a try. A run that got going was paid for, so it does.
            stopped = isinstance(error, asyncio.CancelledError | KeyboardInterrupt)
            outage = isinstance(error, (ModelAPIError, *LOST, *CANT_TEST))
            counts = not stopped and not (outage and (job.record is None or job.record.steps == 0))
            why = "The worker was stopped." if stopped else f"{type(error).__name__}: {error}"
            await self._put_back(claimed, why, counts=counts)
            raise

    async def _put_back(self, claimed: Claim, why: str, *, counts: bool) -> None:
        try:
            status = await signals.put_back(self.store, claimed, why, counts=counts)
            if status == claimed.stage.failed:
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
