"""Set up one bug to show, from its signal to a draft pull request.

    EVAL_DATABASE_URL=… uv run python -m evals.demo ~/inkling-demo --github me/portal-demo

Makes the folder, with the portal as a git repository, the app's .toml file, the signal and the settings, and
a database with the case's events. It touches nothing on GitHub: demo.md has the steps from here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

import asyncpg

from evals.cases import CASES, Case
from evals.database import fill, with_parts
from evals.repo import DOCKERFILE, make_repo
from inkling.outages import CANT_CONNECT, cant_connect

DATABASE = "inkling_demo"
ROLE = "inkling_analyst_demo"


async def set_up(folder: Path, case: Case, admin_url: str, github: str | None) -> None:
    """Everything the demo needs. Raises FileExistsError or DuplicateDatabaseError if some of it is there."""
    admin = await asyncpg.connect(admin_url)
    try:
        folder.mkdir(parents=True)
        await admin.execute(f'CREATE DATABASE "{DATABASE}"')
    finally:
        await admin.close()
    url = with_parts(admin_url, database=DATABASE)
    conn = await asyncpg.connect(url)
    try:
        await fill(conn, case.events(), role=ROLE)
    finally:
        await conn.close()

    await make_repo(folder / "portal")
    shutil.copy(DOCKERFILE, folder / "tests.Dockerfile")
    (folder / "signal.json").write_text(case.signal.model_dump_json(indent=2) + "\n")
    (folder / "app.toml").write_text(
        f"url = {json.dumps(f'https://github.com/{github}' if github else 'portal')}\n\n"
        '[tests]\ndockerfile = "tests.Dockerfile"\ncommand = ["python", "-m", "pytest", "-q"]\nseconds = 60\n'
    )
    settings = folder / "env.sh"
    settings.touch(mode=0o600)  # the address can have a password in it
    settings.write_text(
        f"export DATABASE_URL={shlex.quote(url)}\n"
        f"export ANALYST_DATABASE_URL={shlex.quote(with_parts(url, user=ROLE))}\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals.demo", description="Set up one bug to show.")
    parser.add_argument("folder", type=Path, help="A new folder for it.")
    parser.add_argument("--github", help="owner/name of the repository you'll push the portal to.")
    parser.add_argument(
        "--case",
        default="email",
        choices=[c.name for c in CASES if c.expected == "real"],
        help="Which bug (default: %(default)s).",
    )
    args = parser.parse_args(argv)
    if args.github is not None and not re.fullmatch(r"[\w.-]+/[\w.-]+", args.github):
        parser.error("--github takes owner/name")
    admin_url = os.environ.get("EVAL_DATABASE_URL", "").strip()
    if not admin_url:
        print("EVAL_DATABASE_URL isn't set: a Postgres user that can create databases.", file=sys.stderr)
        return 2
    case = next(c for c in CASES if c.name == args.case)
    folder = args.folder.expanduser().resolve()
    try:
        asyncio.run(set_up(folder, case, admin_url, args.github))
    except FileExistsError:
        print(f"{folder} is already there. Pick another folder.", file=sys.stderr)
        return 1
    except asyncpg.DuplicateDatabaseError:
        folder.rmdir()
        print(f"The database {DATABASE} is already there. demo.md says how to drop it.", file=sys.stderr)
        return 1
    except CANT_CONNECT as error:
        print(cant_connect("EVAL_DATABASE_URL", error), file=sys.stderr)
        return 1
    print(
        f"Ready in {folder}. Next: source {shlex.quote(str(folder / 'env.sh'))}, then the steps in demo.md."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
