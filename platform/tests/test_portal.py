"""The evals' portal and its hidden tests. A hidden test decides whether a fix counts, so each one has to
fail on the bug and pass on a right fix."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cases import CASES, CODE, HIDDEN
from tests.portal import FIXES, copy_portal, run_tests

BUGS = [case.name for case in CASES if case.expected == "real"]


def test_the_portals_own_tests_pass_with_every_bug_in_it(tmp_path: Path) -> None:
    ran = run_tests(copy_portal(tmp_path / "portal"))

    assert ran.returncode == 0, ran.stdout


@pytest.mark.parametrize("bug", BUGS)
def test_a_hidden_test_fails_on_its_bug_and_passes_on_the_fix(tmp_path: Path, bug: str) -> None:
    others = [name for name in FIXES if name != bug]
    broken = run_tests(copy_portal(tmp_path / "broken", *others, hidden=bug), "tests/test_hidden.py")
    assert broken.returncode == 1, broken.stdout  # failed, rather than couldn't run

    fixed = run_tests(copy_portal(tmp_path / "fixed", bug, hidden=bug))
    assert fixed.returncode == 0, fixed.stdout


def test_hidden_tests_are_out_of_the_agents_sight() -> None:
    assert not HIDDEN.is_relative_to(CODE)
    assert sorted(path.stem.removeprefix("test_") for path in HIDDEN.glob("*.py")) == sorted(BUGS)
    assert not any("hidden" in path.read_text().lower() for path in CODE.rglob("*.py"))
