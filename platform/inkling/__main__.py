"""The command line: `inkling ask "question"` and `inkling setup-analyst`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import asyncpg
from pydantic_ai.exceptions import UserError
from pydantic_ai.models import Model

from inkling import harness
from inkling.access import setup_analyst
from inkling.analyst import build_analyst, model_named
from inkling.tools import AnalystDeps


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inkling", description="Ask inkling's agents about your app.")
    commands = parser.add_subparsers(dest="command", required=True)

    ask = commands.add_parser("ask", help="Ask the analyst one question, and watch each step it takes.")
    ask.add_argument("question", help="What you want to know, in plain words.")
    ask.add_argument(
        "--context",
        type=Path,
        default=Path("apps/ssicsim.md"),
        help="The app's file: its goals, flows, events and what's normal (default: %(default)s).",
    )
    ask.add_argument(
        "--model",
        default=os.environ.get("INKLING_MODEL"),
        help="A Pydantic AI model name, e.g. openai:gpt-6.3-astra (default: INKLING_MODEL, else Claude).",
    )
    ask.add_argument(
        "--max-steps",
        type=int,
        default=harness.MAX_STEPS,
        help="Model replies allowed before the run stops without an answer (default: %(default)s).",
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
    if args.max_steps < 1:
        parser.error("--max-steps must be at least 1")
    if model is None:
        try:
            model = model_named(args.model)
        except ImportError:
            provider = str(args.model).partition(":")[0]
            print(f"{args.model!r} needs its extra installed: uv sync --extra {provider}", file=sys.stderr)
            return 2
        except UserError as error:
            print(f"Can't use the model {args.model!r}: {error}", file=sys.stderr)
            return 2
        except Exception as error:  # the provider's own client, e.g. a missing OPENAI_API_KEY
            print(f"Can't use the model {args.model!r}: {type(error).__name__}: {error}", file=sys.stderr)
            return 2
    return asyncio.run(_ask(args.question, args.context, args.max_steps, model))


async def _ask(question: str, context_path: Path, max_steps: int, model: Model) -> int:
    url = os.environ.get("ANALYST_DATABASE_URL", "").strip()
    if not url:
        print("ANALYST_DATABASE_URL isn't set: point it at the database as an analyst role.", file=sys.stderr)
        return 2
    try:
        context = context_path.read_text()
    except OSError as error:
        print(f"Can't read the app's file at {context_path}: {error.strerror}.", file=sys.stderr)
        return 2
    try:
        pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    except (OSError, asyncpg.PostgresError) as error:
        print(f"Can't connect to ANALYST_DATABASE_URL: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    try:
        agent = build_analyst(context, model)
        result = await harness.run(agent, question, AnalystDeps(db=pool), max_steps=max_steps)
    finally:
        await pool.close()
    return 0 if result is not None else 1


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
