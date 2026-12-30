"""The command line: `inkling ask "question"`."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from pydantic_ai.models import Model

from inkling.analyst import build_analyst


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inkling", description="Ask inkling's agents about your app.")
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("ask", help="Ask the analyst one question.")
    ask.add_argument("question", help="What you want to know, in plain words.")
    args = parser.parse_args(argv)

    result = build_analyst(model).run_sync(args.question)
    print(result.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
