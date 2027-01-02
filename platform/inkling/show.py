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

from inkling.models import Finding, Fix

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
    return _columns(table)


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
    elif row["fix"] is not None:
        lines += ["── Fix", textwrap.indent(_fix(row["fix"]), "  ")]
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


def _fix(saved: dict[str, Any]) -> str:
    try:
        return str(Fix.model_validate(saved))
    except ValidationError:
        return json.dumps(saved, indent=2, ensure_ascii=False)


def signals(rows: Sequence[asyncpg.Record]) -> str:
    table = [("Signal", "Added", "App", "Status", "About")]
    for row in rows:
        added = f"{row['created_at'].astimezone():%b %d %H:%M}"
        table.append((str(row["id"]), added, row["app"], row["status"], _shorten(row["summary"])))
    return _columns(table)


def findings(rows: Sequence[asyncpg.Record]) -> str:
    table = [("Signal", "Found", "App", "Status", "Verdict", "Finding")]
    for row in rows:
        found = f"{row['updated_at'].astimezone():%b %d %H:%M}"
        verdict, summary = row["finding"]["verdict"], row["finding"]["summary"]
        table.append((str(row["id"]), found, row["app"], row["status"], verdict, _shorten(summary)))
    return _columns(table)


def finding(row: asyncpg.Record, fix: asyncpg.Record | None = None) -> str:
    """One signal, its finding and its fix, in full."""
    lines = [f"── Signal {row['id']} · {row['app']} · {row['status']}", textwrap.indent(row["summary"], "  ")]
    if row["finding"] is not None:
        lines += ["── Finding", textwrap.indent(_finding(row["finding"]), "  ")]
    if fix is not None:
        lines += ["── Fix", textwrap.indent(_fix(fix["fix"]), "  ")]
        lines.append(f"── What it changes: inkling diff {row['id']}")
    if row["pr_url"]:
        lines.append(f"── Draft PR: {row['pr_url']}")
    if row["reason"]:
        label = {
            "rejected": "Rejected",
            "failed": "No finding",
            "fix_failed": "No fix",
            "pr_failed": "No PR",
        }.get(row["status"], "Last try")
        lines.append(f"── {label}: {row['reason']}")
    if row["run_id"] is not None:
        lines.append(f"── Every step it took: inkling runs {row['run_id']}")
    if row["status"] == "needs_approval":
        lines.append(f'── inkling approve {row["id"]}, or inkling reject {row["id"]} --reason "..."')
    if row["status"] in ("failed", "fix_failed", "pr_failed"):
        lines.append(f"── To queue it again: inkling retry {row['id']}")
    return "\n".join(lines)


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
    if row["fix"] is not None:
        text = f"{row['fix']['outcome'].replace('_', ' ')}: {row['fix']['title']}"
    elif row["finding"] is not None:
        text = f"{row['finding']['verdict']}: {row['finding']['summary']}"
    elif row["signal"] is not None:
        text = row["signal"]["summary"]
    else:
        text = row["question"].rpartition("</now>")[2]
    return _shorten(text)


def _shorten(text: str) -> str:
    return textwrap.shorten(text, 90, placeholder="…")


def _columns(table: Sequence[Sequence[str]]) -> str:
    """Lines with every column but the last padded to line up."""
    widths = [max(map(len, column)) for column in zip(*table, strict=True)][:-1]
    return "\n".join(
        "  ".join([*(cell.ljust(width) for cell, width in zip(line, widths, strict=False)), line[-1]])
        for line in table
    )


def dollars(cost: Decimal | None) -> str:
    return "?" if cost is None else f"${cost:.2f}" if cost >= Decimal("0.1") else f"${cost:.4f}"
