"""Saved runs, as text for the command line."""

from __future__ import annotations

import json
import textwrap
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import asyncpg
from pydantic import ValidationError

from inkling.models import Finding

QUIET_FOR = 15 * 60
"""Seconds without a word from a running run, after which it was probably killed."""


def runs(rows: Sequence[asyncpg.Record]) -> str:
    if not rows:
        return "No runs yet."
    table = [("Run", "Started", "Status", "Steps", "Cost", "About")]
    for row in rows:
        started = f"{row['started_at'].astimezone():%b %d %H:%M}"
        about = _about(row)
        table.append((str(row["id"]), started, _status(row), str(row["steps"]), dollars(row["cost"]), about))
    widths = [max(len(line[i]) for line in table) for i in range(5)]
    return "\n".join(
        "  ".join([*(cell.ljust(width) for cell, width in zip(line, widths, strict=False)), line[5]])
        for line in table
    )


def run(row: asyncpg.Record, steps: Sequence[asyncpg.Record]) -> str:
    """A run in full: what it was asked, every step, and how it ended."""
    lines = [
        f"── Run {row['id']} · {_status(row)} · {row['model']} · {dollars(row['cost'])}",
        textwrap.indent(row["question"], "  "),
    ]
    for step in steps:
        lines.append(
            f"── Step {step['number']} · {step['input_tokens']:,} tokens in, {step['output_tokens']:,} out"
        )
        for label, text in (("thinks", step["thinking"]), ("says", step["said"])):
            if text:
                lines += [f"  {label}:", textwrap.indent(text, "    ")]
        for call in step["calls"]:
            lines += _call(call)
    if row["finding"] is not None:
        lines += ["── Finding", textwrap.indent(_finding(row["finding"]), "  ")]
    elif row["answer"] is not None:
        lines += ["── Answer", textwrap.indent(row["answer"], "  ")]
    else:
        after = f"{len(steps)} step{'' if len(steps) == 1 else 's'}"
        lines.append(f"── No answer after {after}: {row['reason'] or _status(row)}")
    return "\n".join(lines)


def _finding(saved: dict[str, Any]) -> str:
    try:
        return str(Finding.model_validate(saved))
    except ValidationError:  # saved before a change to what a finding needs
        return json.dumps(saved, indent=2, ensure_ascii=False)


def _call(call: dict[str, Any]) -> list[str]:
    tool, args = call["tool"] or "the reply", call["args"]
    lines = []
    if call["tool"]:
        sql = args.get("sql") if isinstance(args, dict) and set(args) == {"sql"} else None
        sent = sql if isinstance(sql, str) else json.dumps(args, indent=2, ensure_ascii=False)
        lines += [f"  calls {tool}:", textwrap.indent(sent, "    ")]
    if call["outcome"] is None:
        lines.append(f"  {tool} hadn't come back")
    elif call["result"] is None:
        lines.append(f"  {tool} was {call['outcome']}")
    else:
        said = {"returned": "returned", "retried": "needs another try"}.get(
            call["outcome"], f"was {call['outcome']}"
        )
        lines += [f"  {tool} {said}:", textwrap.indent(call["result"], "    ")]
    return lines


def _status(row: asyncpg.Record) -> str:
    if row["status"] == "running":
        quiet = (datetime.now(UTC) - row["updated_at"]).total_seconds()
        if quiet > QUIET_FOR:
            return "running? (quiet)"
    return str(row["status"])


def _about(row: asyncpg.Record) -> str:
    if row["finding"] is not None:
        text = f"{row['finding']['verdict']}: {row['finding']['summary']}"
    elif row["signal"] is not None:
        text = row["signal"]["summary"]
    else:
        text = row["question"].rpartition("</now>")[2]
    return textwrap.shorten(text, 90, placeholder="…")


def dollars(cost: Decimal | None) -> str:
    return "?" if cost is None else f"${cost:.2f}" if cost >= Decimal("0.1") else f"${cost:.4f}"
