"""Opens a draft pull request from a saved fix. Plain code does all of it: no model runs here, and none ever
sees the GitHub token.

A finding gets one pull request. Its branch's name and its commit come from the finding, so doing this again
after a crash finds what's already there instead of making a second one.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2

from inkling.models import Finding, Fix
from inkling.repo import AppRepo, RepoUnusable, fresh_clone, git

WAITS = (2, 5, 15)
"""Seconds before each new try, when GitHub can't be reached or fails."""
AUTHOR = {"NAME": "inkling", "EMAIL": "inkling@localhost"}
OUTPUT = 4000
"""Characters of the tests' output that go in the description."""


class NotOpened(Exception):
    """The pull request couldn't be opened, and why."""


@dataclass(frozen=True)
class Approved:
    """A fix whose finding a person approved and whose tests passed."""

    signal_id: int
    added_at: datetime
    finding: Finding
    fix: Fix
    base: str
    diff: str
    test_output: str
    fixed_at: datetime

    @property
    def branch(self) -> str:
        # Another database has its own signal 12, so the number alone could be someone else's branch.
        mark = hashlib.sha256(f"{self.signal_id} {self.added_at.isoformat()}".encode()).hexdigest()[:8]
        return f"inkling/signal-{self.signal_id}-{mark}"


@dataclass(frozen=True)
class GitHub:
    """One repository on GitHub."""

    name: str
    """owner/name"""
    token: str = field(repr=False)
    transport: httpx2.AsyncBaseTransport | None = None

    @property
    def remote(self) -> str:
        return f"https://github.com/{self.name}.git"

    async def call(self, method: str, path: str, **send: Any) -> Any:
        """One request to the repository's API, tried again when GitHub is failing. A second try can't open a
        second pull request: GitHub allows one per branch."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "inkling",
        }
        async with httpx2.AsyncClient(
            base_url=f"https://api.github.com/repos/{self.name}",
            headers=headers,
            timeout=30,
            transport=self.transport,
        ) as client:
            for wait in (*WAITS, None):
                try:
                    reply = await client.request(method, path, **send)
                except httpx2.TransportError as error:
                    why = f"GitHub couldn't be reached: {type(error).__name__}."
                else:
                    if reply.is_success:
                        return reply.json()
                    why = _explain(reply, self.name)
                    if reply.status_code < 500:
                        break
                if wait is not None:
                    await asyncio.sleep(wait)
        raise NotOpened(why)

    async def find(self, branch: str) -> str | None:
        """The link of the pull request from a branch, open or not, or None."""
        owner = self.name.split("/")[0]
        found = await self.call("GET", "/pulls", params={"head": f"{owner}:{branch}", "state": "all"})
        return str(found[0]["html_url"]) if found else None

    def push_settings(self) -> Mapping[str, str]:
        """Git's settings for the token, as environment variables: arguments can be seen by other programs,
        and a URL ends up in error messages."""
        login = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {login}",
        }


async def open_draft(approved: Approved, repo: AppRepo, github: GitHub) -> str:
    """Push the fix to a branch of its own and open a draft pull request. Returns its link.

    Raises NotOpened with what to do about it."""
    there = await github.find(approved.branch)
    if there is not None:
        return there
    try:
        await _push(approved, repo, github)
    except RepoUnusable as error:
        raise NotOpened(f"The fix couldn't be pushed. {error}") from error
    pull = {
        "title": _plain(" ".join(approved.fix.title.split())),
        "head": approved.branch,
        "base": repo.branch,
        "body": describe(approved),
        "draft": True,
    }
    try:
        return str((await github.call("POST", "/pulls", json=pull))["html_url"])
    except NotOpened:
        # A try that seemed to fail can have worked.
        there = await github.find(approved.branch)
        if there is None:
            raise
        return there


async def _push(approved: Approved, repo: AppRepo, github: GitHub) -> None:
    """Commit the saved diff in a fresh clone, and push that to the finding's branch. Never forced."""
    assert approved.branch.startswith("inkling/") and approved.branch != repo.branch
    async with fresh_clone(repo, at=approved.base) as clone:
        with tempfile.TemporaryDirectory() as folder:
            diff = Path(folder) / "fix.diff"
            diff.write_text(approved.diff)
            await git("apply", "--index", str(diff), cwd=clone.root)
        message = f"{approved.fix.title}\n\n{approved.fix.cause}\n\n{approved.fix.explanation}\n"
        # The same commit every time, so that pushing it again changes nothing.
        who = {f"GIT_{role}_{key}": said for role in ("AUTHOR", "COMMITTER") for key, said in AUTHOR.items()}
        when = {f"GIT_{role}_DATE": approved.fixed_at.isoformat() for role in ("AUTHOR", "COMMITTER")}
        await git("commit", "--quiet", "--no-gpg-sign", "-m", message, cwd=clone.root, env=who | when)
        target = f"HEAD:refs/heads/{approved.branch}"
        await git("push", "--quiet", github.remote, target, cwd=clone.root, env=github.push_settings())


def describe(approved: Approved) -> str:
    """The pull request's description, from the finding and the fix."""
    finding, fix = approved.finding, approved.fix
    lines = [
        "## Problem",
        _plain(finding.summary),
        f"**Where:** {_plain(finding.scope)}",
        "## Cause",
        _plain(fix.cause),
        *(f"- `{ref.path}:{ref.line}`: {_plain(ref.why)}" for ref in finding.code),
        "## Evidence",
    ]
    for item in finding.evidence:
        lines += [_plain(item.claim), _details("Query", item.sql, "sql")]
    lines += [
        f"**Checked against:** {_plain(finding.evidence_against)}",
        "## Fix",
        _plain(fix.explanation),
        f"**To review:** {_plain(fix.risks)}",
        "## Tests",
        _tested(fix),
        _details("What the tests printed", approved.test_output[-OUTPUT:], ""),
        "---",
        f"Opened by inkling from finding {approved.signal_id}, which a person approved. "
        "The code was written by an AI agent, so review it as you would anyone's.",
    ]
    return "\n\n".join(lines)


def _tested(fix: Fix) -> str:
    if not fix.tests:
        return f"All tests pass with the fix. There's no new test: {_plain(fix.no_test or '')}"
    names = ", ".join(f"`{path}`" for path in fix.tests)
    return f"All tests pass with the fix. Without it, the new ones fail: {names}."


def _plain(text: str) -> str:
    """A model's text, without what GitHub acts on: `@name` notifies a person and `#12` links an issue, which
    `fixes #12` would close."""
    return re.sub(r"@(?=\w)|#(?=\d)", lambda found: f"{found[0]}\u200b", text.strip())


def _details(title: str, text: str, language: str) -> str:
    longest = max((len(ticks) for ticks in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"<details><summary>{title}</summary>\n\n{fence}{language}\n{text.strip()}\n{fence}\n\n</details>"


def _explain(reply: httpx2.Response, name: str) -> str:
    try:
        said = reply.json()
        detail = "; ".join(
            [str(said.get("message", "")), *(str(e.get("message", e)) for e in said.get("errors", []))]
        )
    except (json.JSONDecodeError, AttributeError):
        detail = reply.text[:200]
    hint = {
        401: " Check GITHUB_TOKEN: it's wrong or has expired.",
        403: f" GITHUB_TOKEN needs to read and write {name}'s contents and pull requests.",
        404: f" Check that {name} exists and that GITHUB_TOKEN can reach it.",
    }.get(reply.status_code, "")
    return f"GitHub said {reply.status_code}: {detail}.{hint}"
