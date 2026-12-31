"""The command line: `inkling ask "question"` and `inkling setup-analyst`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import asyncpg
from pydantic_ai.models import Model

from inkling import harness
from inkling.access import setup_analyst
from inkling.analyst import build_analyst
from inkling.tools import AnalystDeps


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inkling", description="Ask inkling's agents about your app.")
    commands = parser.add_subparsers(dest="command", required=True)

    ask = commands.add_parser("ask", help="Ask the analyst one question, and watch each step it takes.")
    ask.add_argument("question", help="What you want to know, in plain words.")
    ask.add_argument(
        "--context",
        type=Path,
        default=Path("inkling.md"),
        help="The app's description: its goals, flows and what's normal (default: ./inkling.md).",
    )

    setup = commands.add_parser(
        "setup-analyst",
        help="Make a database role that can read only one app's events. Uses DATABASE_URL, as an admin.",
    )
    setup.add_argument("--app", required=True, help="The app, as the collector's WRITE_KEYS names it.")
    setup.add_argument("--role", required=True, help="The role to make, e.g. inkling_analyst_ssicsim.")

    args = parser.parse_args(argv)
    if args.command == "setup-analyst":
        return asyncio.run(_setup(args.app, args.role))
    return asyncio.run(_ask(args.question, args.context, model))


async def _ask(question: str, context_path: Path, model: Model | None) -> int:
    url = os.environ.get("ANALYST_DATABASE_URL", "").strip()
    if not url:
        print("ANALYST_DATABASE_URL isn't set: point it at the database as an analyst role.", file=sys.stderr)
        return 2
    try:
        context = context_path.read_text()
    except OSError as error:
        print(f"Can't read the app's context at {context_path}: {error.strerror}.", file=sys.stderr)
        return 2
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    try:
        await harness.run(build_analyst(context, model), question, AnalystDeps(db=pool))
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
    conn = await asyncpg.connect(url)
    try:
        await setup_analyst(conn, app=app, role=role)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    finally:
        await conn.close()
    print(f"{role} can now read {app}'s events, and nothing else.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
