"""The command line: `inkling ask "question"`, `inkling investigate signal.json` and
`inkling setup-analyst`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import asyncpg
from pydantic import ValidationError
from pydantic_ai.models import Model

from inkling import harness, show
from inkling.access import setup_analyst
from inkling.analyst import ModelUnusable, at_time, build_analyst, build_investigator, choose_model
from inkling.models import Signal
from inkling.outages import CANT_CONNECT, DatabaseUnavailable, cant_connect
from inkling.store import RunRecord, open_store
from inkling.tools import AnalystDeps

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
    for command, steps in ((ask, harness.MAX_STEPS), (investigate, INVESTIGATE_STEPS)):
        command.add_argument(
            "--context",
            type=Path,
            default=Path("apps/ssicsim.md"),
            help="The app's file: its goals, flows, events and what's normal (default: %(default)s).",
        )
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

    args = parser.parse_args(argv)
    if args.command == "runs":
        return asyncio.run(_runs(args.id))
    if args.command == "setup-analyst":
        return asyncio.run(_setup(args.app, args.role))
    if args.max_steps < 1:
        parser.error("--max-steps must be at least 1")
    if args.code is not None and not args.code.is_dir():
        print(f"--code {args.code} isn't a folder.", file=sys.stderr)
        return 2
    if model is None:
        try:
            model = choose_model(args.model)
        except ModelUnusable as error:
            print(error, file=sys.stderr)
            return 2
    question: str | Signal
    if args.command == "investigate":
        try:
            question = Signal.model_validate_json(args.signal.read_text())
        except OSError as error:
            print(f"Can't read the signal at {args.signal}: {error.strerror}.", file=sys.stderr)
            return 2
        except ValidationError as error:
            print(f"{args.signal} isn't a signal: {error}", file=sys.stderr)
            return 2
    else:
        question = args.question
    try:
        return asyncio.run(_run(question, args.context, args.code, args.max_steps, model))
    except KeyboardInterrupt:
        return 130


async def _run(
    question: str | Signal, context_path: Path, code: Path | None, max_steps: int, model: Model
) -> int:
    """Ask a question, or investigate a signal: the same loop, ending in words or in a Finding."""
    url = os.environ.get("ANALYST_DATABASE_URL", "").strip()
    if not url:
        print("ANALYST_DATABASE_URL isn't set: point it at the database as an analyst role.", file=sys.stderr)
        return 2
    try:
        context = context_path.read_text()
    except OSError as error:
        print(f"Can't read the app's file at {context_path}: {error.strerror}.", file=sys.stderr)
        return 2
    asked = question.prompt() if isinstance(question, Signal) else question
    try:
        prompt = at_time(asked, datetime.now(UTC), context)
    except ZoneInfoNotFoundError as error:
        print(f"The Timezone in {context_path} isn't one: {error.args[0]}.", file=sys.stderr)
        return 2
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


async def _runs(run_id: int | None) -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL isn't set: point it at the database the runs are saved in.", file=sys.stderr)
        return 2
    try:
        async with open_store(url) as store:
            if run_id is None:
                print(show.runs(await store.runs()))
                return 0
            found = await store.run(run_id)
    except DatabaseUnavailable as error:
        print(error, file=sys.stderr)
        return 1
    if found is None:
        print(f"There's no run {run_id}.", file=sys.stderr)
        return 1
    print(show.run(*found))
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
