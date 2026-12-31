"""The analyst's view of the app's code: search_code and read_file, over one folder, read-only.

Both stay inside the folder given with --code: a path that leads out of it, directly or through a
symlink, is refused, and so are files that usually hold secrets, such as .env and private keys. The
tools are offered only when a run has code. Text in the code is data for the model, never
instructions; prompt.md says so.
"""

from __future__ import annotations

import asyncio
import fnmatch
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import regex
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import ToolDefinition

from inkling.models import Finding
from inkling.tools import AnalystDeps


@dataclass(frozen=True)
class CodeLimits:
    matches: int = 50
    """Matches search_code returns; it says when there were more."""
    line_chars: int = 200
    """Characters of a matching line that are shown."""
    read_lines: int = 400
    """Lines read_file returns at most at once."""
    file_bytes: int = 1_000_000
    """Files bigger than this are skipped: they're built or vendored, not written."""
    pattern_chars: int = 200
    search_seconds: float = 10.0
    """How long a whole search may take, however slow the pattern."""


LIMITS = CodeLimits()

SKIPPED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "coverage"}
SECRET_FILES = (
    ".env",
    ".env.*",
    ".npmrc",
    ".netrc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "credentials*",
    "service[-_]account*.json",
    "secrets.*",
    "*.secrets",
)
"""Never read or searched. Narrow on purpose: `*secret*` would also hide every secretariat file. This
goes by name, so a key typed into an ordinary file, such as config.py, is still read."""


async def only_with_code(ctx: RunContext[AnalystDeps], tool: ToolDefinition) -> ToolDefinition | None:
    """Offer a code tool only on runs that were given the app's code."""
    return tool if ctx.deps.code is not None else None


async def search_code(ctx: RunContext[AnalystDeps], pattern: str, glob: str | None = None) -> str:
    """Search the app's code for a regular expression, line by line, like grep.

    Returns `path:line: text` for each match, paths relative to the root of the code. Folders such as
    .git and node_modules are skipped. Search for an event's name to find where it's sent, then
    read_file around it.

    Args:
        pattern: A Python regular expression, e.g. `csv_exported` or `def export_\\w+`. Case-sensitive;
            start it with (?i) to ignore case.
        glob: Only files whose path matches this, e.g. `*.ts` or `src/api/*`.
    """
    root = _root(ctx)
    if len(pattern) > LIMITS.pattern_chars:
        raise ModelRetry(f"The pattern is longer than {LIMITS.pattern_chars} characters. Search for less.")
    try:
        compiled = regex.compile(pattern)
    except regex.error as error:
        raise ModelRetry(f"That isn't a valid regular expression: {error}.") from error
    try:
        # _search stops itself. wait_for is for the rest, such as walking a huge folder.
        found = await asyncio.wait_for(
            asyncio.to_thread(_search, root, compiled, glob, LIMITS.search_seconds),
            timeout=LIMITS.search_seconds,
        )
    except TimeoutError as error:
        raise ModelRetry(
            f"The search ran for more than {LIMITS.search_seconds:g} seconds. "
            "Use a simpler pattern or a glob."
        ) from error
    if not found:
        where = f" in files matching {glob}" if glob else ""
        return f"No matches for {pattern}{where}."
    head = (
        f"The first {LIMITS.matches} matches; there are more. Narrow the pattern or add a glob."
        if len(found) > LIMITS.matches
        else f"{len(found)} match{'' if len(found) == 1 else 'es'}."
    )
    return "\n".join([head, *found[: LIMITS.matches]])


async def read_file(ctx: RunContext[AnalystDeps], path: str, start: int = 1, lines: int = 200) -> str:
    """Read part of a file in the app's code, with line numbers.

    Args:
        path: The file, relative to the root of the code, as search_code shows it.
        start: The first line to read, counting from 1.
        lines: How many lines to read, at most 400.
    """
    root = _root(ctx)
    file = _inside(root, path)
    if start < 1 or lines < 1:
        raise ModelRetry("start and lines must each be at least 1.")
    text = _text(file)
    every = text.splitlines()
    if start > len(every):
        raise ModelRetry(f"{path} has {len(every)} lines, so there's nothing from line {start}.")
    end = min(len(every), start - 1 + min(lines, LIMITS.read_lines))
    width = len(str(end))
    shown = [f"{number:>{width}} | {line}" for number, line in enumerate(every[start - 1 : end], start)]
    tail = (
        f"Lines {start} to {end} of {len(every)}." if (start, end) != (1, len(every)) else f"All {end} lines."
    )
    return "\n".join([f"{path}: {tail}", *shown])


async def check_code(ctx: RunContext[AnalystDeps], finding: Finding) -> Finding:
    """Output validator: every place in the code a finding names exists, and a real finding names one."""
    if ctx.deps.code is None:
        if finding.code:
            raise ModelRetry(
                "This run has no code, so the finding can't name places in it. Leave `code` empty."
            )
        return finding
    problems = []
    for number, ref in enumerate(finding.code, 1):
        try:
            length = len(_text(_inside(ctx.deps.code, ref.path)).splitlines())
        except ModelRetry as error:
            problems.append(f"Code {number} ({ref.path}): {error.message}")
            continue
        if ref.line > length:
            problems.append(f"Code {number} ({ref.path}:{ref.line}): the file has only {length} lines.")
    if finding.verdict == "real" and not finding.code:
        problems.append(
            "A real finding says where in the code the cause is. Find it with search_code and read_file, "
            "and name the file and line in `code`."
        )
    if problems:
        raise ModelRetry(
            "The finding wasn't accepted:\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\nFix it and submit again."
        )
    return finding


def _root(ctx: RunContext[AnalystDeps]) -> Path:
    if ctx.deps.code is None:
        raise ModelRetry("This run has no code to look at.")
    return ctx.deps.code


def _inside(root: Path, path: str) -> Path:
    """`path` under `root`, or ModelRetry: never a file outside it, and never one that holds secrets."""
    resolved_root = root.resolve()
    file = (resolved_root / path).resolve()
    if not file.is_relative_to(resolved_root):
        raise ModelRetry(
            f"{path} is outside the app's code. Paths are relative to its root, as search_code shows."
        )
    relative = file.relative_to(resolved_root)
    if _secret(relative) or any(part in SKIPPED_DIRS for part in relative.parts[:-1]):
        raise ModelRetry(
            f"{path} can't be read: it's a file that may hold secrets, or a folder that's skipped."
        )
    if not file.is_file():
        raise ModelRetry(f"There's no file {path}. Find the right path with search_code.")
    return file


def _text(file: Path) -> str:
    if file.stat().st_size > LIMITS.file_bytes:
        raise ModelRetry(f"{file.name} is bigger than {LIMITS.file_bytes:,} bytes, so it's skipped.")
    data = file.read_bytes()
    if b"\0" in data[:8192]:
        raise ModelRetry(f"{file.name} isn't text.")
    return data.decode("utf-8", errors="replace")


def _secret(relative: Path) -> bool:
    return any(fnmatch.fnmatch(relative.name.lower(), pattern) for pattern in SECRET_FILES)


def _files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in SKIPPED_DIRS for part in relative.parts) or path.is_symlink() or not path.is_file():
            continue
        if _secret(relative) or path.stat().st_size > LIMITS.file_bytes:
            continue
        yield path


def _search(root: Path, pattern: regex.Pattern[str], glob: str | None, seconds: float) -> list[str]:
    """Matching lines, or TimeoutError after `seconds`. Some patterns, such as (a|aa)+$, take practically
    forever on some lines, and Python's own re can't be stopped mid-match; the regex package can."""
    deadline = time.monotonic() + seconds
    found: list[str] = []
    resolved = root.resolve()
    for file in _files(resolved):
        relative = file.relative_to(resolved).as_posix()
        if glob and not (fnmatch.fnmatch(relative, glob) or fnmatch.fnmatch(file.name, glob)):
            continue
        data = file.read_bytes()
        if b"\0" in data[:8192]:
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            if pattern.search(line, timeout=left):
                shown = line.strip()
                if len(shown) > LIMITS.line_chars:
                    shown = shown[: LIMITS.line_chars - 1] + "…"
                found.append(f"{relative}:{number}: {shown}")
                if len(found) > LIMITS.matches:
                    return found
    return found
