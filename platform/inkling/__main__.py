"""The command line: `inkling ask "question"`, `inkling investigate signal.json` and
`inkling setup-analyst`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from signal import SIGTERM
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

import asyncpg
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model

from inkling import harness, show, signals
from inkling.access import APP_NAME, setup_analyst
from inkling.analyst import ModelUnusable, at_time, build_analyst, build_investigator, choose_model
from inkling.coding import MAX_STEPS as FIX_STEPS
from inkling.models import Signal
from inkling.outages import CANT_CONNECT, DatabaseUnavailable, cant_connect, explain
from inkling.pull_request import GitHub
from inkling.repo import AppRepo, RepoUnusable, load_repo
from inkling.store import RunRecord, Store, open_store
from inkling.tools import AnalystDeps
from inkling.worker import CANT_TEST, Investigate, Job, OpenPr, Worker, WriteFix

INVESTIGATE_STEPS = 30
"""An investigation narrows down, then checks its own explanation, so it gets more steps than a question."""


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inkling", description="Ask inkling's agents about your app.")
    commands = parser.add_subparsers(dest="command", required=True)

    ask = commands.add_parser("ask", help="Ask the analyst one question, and watch each step it takes.")
    ask.add_argument("question", help="What you want to know, in plain words.")
    investigate = commands.add_parser(
        "investigate", help="Hand the analyst a signal, and watch it work out whether it's real."
    )
    investigate.add_argument(
        "signal",
        type=Path,
        help='A JSON file: {"summary": "what looks wrong", "sql": "the query that shows it"}.',
    )
    worker = commands.add_parser(
        "worker", help="Investigate pending signals as they come, until you stop it with Ctrl-C."
    )
    worker.add_argument("--once", action="store_true", help="Stop when no signal is waiting.")
    worker.add_argument(
        "--fix-steps", type=int, default=FIX_STEPS, help="As --max-steps, for a fix (default: %(default)s)."
    )
    fix = commands.add_parser(
        "fix", help="Have the coding agent fix one approved finding, and save the diff."
    )
    fix.add_argument("id", type=int, help="The finding's signal, as inkling findings lists it.")
    pr = commands.add_parser("pr", help="Open a draft pull request with a finding's fix.")
    pr.add_argument("id", type=int, help="Its signal, as inkling findings lists it.")
    pr.add_argument("--app", default="ssicsim", help="The app it's about (default: %(default)s).")
    for command in (worker, fix, pr):
        command.add_argument(
            "--repo",
            type=Path,
            required=command is not worker,
            help="The app's .toml file: its repository and how its tests run."
            + (" With it, approved findings are fixed too." if command is worker else ""),
        )
    for command, steps in (
        (ask, harness.MAX_STEPS),
        (investigate, INVESTIGATE_STEPS),
        (worker, INVESTIGATE_STEPS),
        (fix, FIX_STEPS),
    ):
        command.add_argument(
            "--context",
            type=Path,
            default=Path("apps/ssicsim.md"),
            help="The app's file: its goals, flows, events and what's normal (default: %(default)s).",
        )
        if command is not fix:
            command.add_argument(
                "--code",
                type=Path,
                help="The app's code, for the analyst to look at. Without it the analyst sees only events.",
            )
        command.add_argument(
            "--model",
            default=os.environ.get("INKLING_MODEL"),
            help="A Pydantic AI model name, e.g. openai:gpt-6.3-astra or google:gemini-3.8-flash "
            "(default: INKLING_MODEL, else Claude).",
        )
        command.add_argument(
            "--max-steps",
            type=int,
            default=steps,
            help="Model replies allowed before the run stops without an answer (default: %(default)s).",
        )

    setup = commands.add_parser(
        "setup-analyst",
        help="Make a database role that can read only one app's events. Uses DATABASE_URL, as an admin.",
    )
    setup.add_argument("--app", required=True, help="The app, as the collector's WRITE_KEYS names it.")
    setup.add_argument("--role", required=True, help="The role to make, e.g. inkling_analyst_ssicsim.")

    runs = commands.add_parser("runs", help="The newest runs, or one run with every step it took.")
    runs.add_argument("id", type=int, nargs="?", help="The run to show in full.")

    add = commands.add_parser("add-signal", help="Queue a signal, for a worker to investigate.")
    add.add_argument("signal", type=Path, help="A JSON file, as for investigate.")
    add.add_argument("--app", default="ssicsim", help="The app it's about (default: %(default)s).")
    commands.add_parser("signals", help="The newest signals, and where each one is.")
    findings = commands.add_parser("findings", help="The findings waiting for your approval.")
    findings.add_argument("id", type=int, nargs="?", help="The signal whose finding to show in full.")
    findings.add_argument("--all", action="store_true", help="Also those approved, rejected or closed.")
    approve = commands.add_parser("approve", help="Approve a finding.")
    approve.add_argument("id", type=int, help="Its signal, as inkling findings lists it.")
    diff = commands.add_parser("diff", help="Print a finding's fix, for git apply.")
    diff.add_argument("id", type=int, help="Its signal, as inkling findings lists it.")
    retry = commands.add_parser("retry", help="Queue a failed signal again.")
    retry.add_argument("id", type=int, help="The signal, as inkling signals lists it.")
    reject = commands.add_parser("reject", help="Reject a finding, and say why.")
    reject.add_argument("id", type=int, help="Its signal, as inkling findings lists it.")
    reject.add_argument("--reason", required=True, help="Why, in a sentence. It's kept with the finding.")

    args = parser.parse_args(argv)
    if args.command == "runs":
        return asyncio.run(_with_store(lambda store: _runs(store, args.id)))
    if args.command == "signals":
        return asyncio.run(_with_store(_signals))
    if args.command == "findings":
        return asyncio.run(_with_store(lambda store: _findings(store, args.id, args.all)))
    if args.command == "approve":
        return asyncio.run(_with_store(lambda store: _decide(store, args.id, None)))
    if args.command == "pr":
        try:
            pr_repo = load_repo(args.repo)
        except RepoUnusable as error:
            print(error, file=sys.stderr)
            return 2
        return asyncio.run(_with_store(lambda store: _pr(store, args.id, args.app, pr_repo)))
    if args.command == "diff":
        return asyncio.run(_with_store(lambda store: _diff(store, args.id)))
    if args.command == "retry":
        return asyncio.run(_with_store(lambda store: _retry(store, args.id)))
    if args.command == "reject":
        if not args.reason.strip():
            parser.error("--reason can't be empty")
        return asyncio.run(_with_store(lambda store: _decide(store, args.id, args.reason.strip())))
    if args.command == "add-signal":
        if not APP_NAME.fullmatch(args.app):
            parser.error("--app must be lowercase letters, digits, - or _")
        queued = _read_signal(args.signal)
        if queued is None:
            return 2
        return asyncio.run(_with_store(lambda store: _add(store, queued, args.app)))
    if args.command == "setup-analyst":
        return asyncio.run(_setup(args.app, args.role))
    if args.max_steps < 1:
        parser.error("--max-steps must be at least 1")
    repo = None
    if args.command in ("worker", "fix") and args.repo is not None:
        try:
            repo = load_repo(args.repo)
        except RepoUnusable as error:
            print(error, file=sys.stderr)
            return 2
    if args.command != "fix" and args.code is not None and not args.code.is_dir():
        print(f"--code {args.code} isn't a folder.", file=sys.stderr)
        return 2
    if model is None:
        try:
            model = choose_model(args.model)
        except ModelUnusable as error:
            print(error, file=sys.stderr)
            return 2
    if args.command == "worker":
        return _until_stopped(
            _with_store(
                lambda store: _work(
                    store,
                    args.context,
                    args.code,
                    args.max_steps,
                    model,
                    args.once,
                    repo=repo,
                    fix_steps=args.fix_steps,
                )
            )
        )
    if args.command == "fix":
        assert repo is not None
        return _until_stopped(
            _with_store(lambda store: _fix(store, args.id, args.context, repo, args.max_steps, model))
        )
    question: str | Signal
    if args.command == "investigate":
        read = _read_signal(args.signal)
        if read is None:
            return 2
        question = read
    else:
        question = args.question
    try:
        return asyncio.run(_run(question, args.context, args.code, args.max_steps, model))
    except KeyboardInterrupt:
        return 130


def _read_signal(path: Path) -> Signal | None:
    """The signal in a JSON file, or None after saying what's wrong with it."""
    try:
        return Signal.model_validate_json(path.read_text())
    except OSError as error:
        print(f"Can't read the signal at {path}: {error.strerror}.", file=sys.stderr)
    except ValidationError as error:
        print(f"{path} isn't a signal: {error}", file=sys.stderr)
    return None


def _read_context(path: Path) -> str | None:
    """The app's file, or None after saying what's wrong with it."""
    try:
        context = path.read_text()
        at_time("", datetime.now(UTC), context)
    except OSError as error:
        print(f"Can't read the app's file at {path}: {error.strerror}.", file=sys.stderr)
        return None
    except ZoneInfoNotFoundError as error:
        print(f"The Timezone in {path} isn't one: {error.args[0]}.", file=sys.stderr)
        return None
    return context


async def _run(
    question: str | Signal, context_path: Path, code: Path | None, max_steps: int, model: Model
) -> int:
    """Ask a question, or investigate a signal: the same loop, ending in words or in a Finding."""
    url = os.environ.get("ANALYST_DATABASE_URL", "").strip()
    if not url:
        print("ANALYST_DATABASE_URL isn't set: point it at the database as an analyst role.", file=sys.stderr)
        return 2
    context = _read_context(context_path)
    if context is None:
        return 2
    asked = question.prompt() if isinstance(question, Signal) else question
    prompt = at_time(asked, datetime.now(UTC), context)
    try:
        pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    except CANT_CONNECT as error:
        print(cant_connect("ANALYST_DATABASE_URL", error), file=sys.stderr)
        return 1
    signal = question if isinstance(question, Signal) else None
    deps = AnalystDeps(db=pool, code=code)
    try:
        async with _saving(app=context_path.stem, model=model, question=prompt, signal=signal) as record:
            if signal is not None:
                investigator = build_investigator(context, model)
                found = await harness.run(
                    investigator, prompt, deps, max_steps=max_steps, record=record, heading="Signal"
                )
                ok = found is not None
            else:
                analyst = build_analyst(context, model)
                ok = await harness.run(analyst, prompt, deps, max_steps=max_steps, record=record) is not None
            if record is not None:
                print(f"── Saved as run {record.id}. To see it again: inkling runs {record.id}")
    except DatabaseUnavailable as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        await pool.close()
    return 0 if ok else 1


@asynccontextmanager
async def _saving(
    *, app: str, model: Model, question: str, signal: Signal | None
) -> AsyncIterator[RunRecord | None]:
    """A new run in the store at DATABASE_URL, or None when that isn't set."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL isn't set, so this run won't be saved.", file=sys.stderr)
        yield None
        return
    async with open_store(url) as store:
        yield await store.start_run(app=app, model=model.model_name, question=question, signal=signal)


async def _with_store(use: Callable[[Store], Awaitable[int]]) -> int:
    """Run a command on the store at DATABASE_URL."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL isn't set: point it at the database runs are saved in.", file=sys.stderr)
        return 2
    try:
        async with open_store(url) as store:
            return await use(store)
    except DatabaseUnavailable as error:
        print(error, file=sys.stderr)
        return 1


async def _runs(store: Store, run_id: int | None) -> int:
    if run_id is None:
        print(show.runs(await store.runs()))
        return 0
    found = await store.run(run_id)
    if found is None:
        print(f"There's no run {run_id}.", file=sys.stderr)
        return 1
    print(show.run(*found))
    return 0


async def _add(store: Store, signal: Signal, app: str) -> int:
    print(f"Added signal {await signals.add(store, signal, app=app)}.")
    return 0


async def _signals(store: Store) -> int:
    rows = await signals.newest(store)
    print(show.signals(rows) if rows else "No signals yet. Add one with inkling add-signal.")
    return 0


async def _findings(store: Store, signal_id: int | None, every: bool) -> int:
    if signal_id is None:
        statuses = signals.WITH_FINDINGS if every else signals.WAITING
        rows = await signals.newest(store, statuses=statuses)
        nothing = "No findings yet." if every else "Nothing is waiting for approval."
        print(show.findings(rows) if rows else nothing)
        return 0
    row = await signals.get(store, signal_id)
    if row is None:
        print(f"There's no signal {signal_id}.", file=sys.stderr)
        return 1
    print(show.finding(row, await signals.newest_fix(store, signal_id)))
    return 0


async def _decide(store: Store, signal_id: int, reason: str | None) -> int:
    """Approve a finding, or reject it when there's a reason."""
    try:
        if reason is None:
            row = await signals.approve(store, signal_id)
        else:
            row = await signals.reject(store, signal_id, reason)
    except signals.NotWaiting as error:
        print(error, file=sys.stderr)
        return 1
    print(f"{row['status'].capitalize()} signal {signal_id}: {row['finding']['summary']}")
    return 0


async def _diff(store: Store, signal_id: int) -> int:
    fix = await signals.newest_fix(store, signal_id)
    if fix is None:
        print(f"Signal {signal_id} has no fix.", file=sys.stderr)
        return 1
    print(fix["diff"], end="")
    return 0


async def _fix(
    store: Store, signal_id: int, context_path: Path, repo: AppRepo, max_steps: int, model: Model
) -> int:
    context = _read_context(context_path)
    if context is None:
        return 2
    app = context_path.stem
    job = WriteFix(store, repo, app=app, context=context, model=model, max_steps=max_steps)
    return await _one(store, signal_id, job, app=app, needs="an approved finding")


async def _pr(store: Store, signal_id: int, app: str, repo: AppRepo) -> int:
    github = _github(repo)
    if isinstance(github, str):
        print(github, file=sys.stderr)
        return 2
    return await _one(store, signal_id, OpenPr(store, repo, github), app=app, needs="a tested fix")


async def _one(store: Store, signal_id: int, job: Job, *, app: str, needs: str) -> int:
    """Do one job on one signal, now."""
    await signals.put_back_abandoned(store)
    row = await signals.get(store, signal_id)
    if row is not None and row["app"] == app and row["status"] == job.stage.failed:
        await signals.retry(store, signal_id)
    claimed = await signals.claim(store, app=app, stage=job.stage, signal_id=signal_id)
    if claimed is None:
        why = "there's no such signal" if row is None else f"it's {row['app']}'s, and {row['status']}"
        print(f"This takes {needs} of {app}. Signal {signal_id}: {why}.", file=sys.stderr)
        return 1
    try:
        return 0 if await Worker(store, [job], app=app).work_on(job, claimed) else 1
    except ModelAPIError as error:
        print(explain(error), file=sys.stderr)
    except CANT_TEST as error:
        print(error, file=sys.stderr)
    return 1


def _github(repo: AppRepo) -> GitHub | str:
    """Where pull requests go, or why there can't be any. The token is read here, and given only to the code
    that pushes."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if repo.github is None:
        return f"{repo.url} isn't on GitHub, so there's nowhere to open a pull request."
    if not token:
        return "GITHUB_TOKEN isn't set, so no pull request can be opened."
    return GitHub(repo.github, token)


async def _retry(store: Store, signal_id: int) -> int:
    try:
        status = await signals.retry(store, signal_id)
    except signals.NotWaiting as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Signal {signal_id} is {status} again.")
    return 0


def _until_stopped(work: Coroutine[Any, Any, int]) -> int:
    """Run until it ends, Ctrl-C, or a `kill`, which gets the same chance to clean up as Ctrl-C."""

    async def run() -> int:
        task = asyncio.current_task()
        assert task is not None
        asyncio.get_running_loop().add_signal_handler(SIGTERM, task.cancel)
        return await work

    try:
        return asyncio.run(run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("Stopped.")
        return 130


async def _work(
    store: Store,
    context_path: Path,
    code: Path | None,
    max_steps: int,
    model: Model,
    once: bool,
    *,
    repo: AppRepo | None,
    fix_steps: int,
) -> int:
    url = os.environ.get("ANALYST_DATABASE_URL", "").strip()
    if not url:
        print("ANALYST_DATABASE_URL isn't set: point it at the database as an analyst role.", file=sys.stderr)
        return 2
    context = _read_context(context_path)
    if context is None:
        return 2
    try:
        pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    except CANT_CONNECT as error:
        print(cant_connect("ANALYST_DATABASE_URL", error), file=sys.stderr)
        return 1
    deps = AnalystDeps(db=pool, code=code)
    app = context_path.stem
    # What's furthest along goes first.
    jobs: list[Job] = [Investigate(store, deps, app=app, context=context, model=model, max_steps=max_steps)]
    if repo is not None:
        jobs.insert(0, WriteFix(store, repo, app=app, context=context, model=model, max_steps=fix_steps))
        github = _github(repo)
        if isinstance(github, GitHub):
            jobs.insert(0, OpenPr(store, repo, github))
            print(f"Each fix gets a draft pull request on {github.name}.")
        else:
            print(f"{github} Fixes are saved: inkling diff shows one.")
    try:
        await Worker(store, jobs, app=app).run(once=once)
    except ModelAPIError as error:
        print(f"{explain(error)} The worker stopped.", file=sys.stderr)
        return 1
    except CANT_TEST as error:
        print(f"{error} The worker stopped.", file=sys.stderr)
        return 1
    finally:
        await pool.close()
    return 0


async def _setup(app: str, role: str) -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print(
            "DATABASE_URL isn't set: point it at the database as a user that can create roles.",
            file=sys.stderr,
        )
        return 2
    try:
        conn = await asyncpg.connect(url)
    except CANT_CONNECT as error:
        print(cant_connect("DATABASE_URL", error), file=sys.stderr)
        return 1
    try:
        await setup_analyst(conn, app=app, role=role)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    except asyncpg.UndefinedTableError:
        print("There's no events table yet. Start the collector on this database first.", file=sys.stderr)
        return 1
    except asyncpg.PostgresError as error:
        print(f"Couldn't set up {role}: {error}", file=sys.stderr)
        return 1
    finally:
        await conn.close()
    print(f"{role} can now read {app}'s events, and nothing else.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
