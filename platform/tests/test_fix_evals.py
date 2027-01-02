"""The coding agent's evals: a right fix passes, a wrong one is caught by the test the agent never saw."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals import fix
from evals.cases import CODE
from tests.coder import new_test, playing, right_steps, submit


def test_each_bug_has_a_finding_that_fits_the_code() -> None:
    for case in fix.BUGS:
        finding = fix.saved_finding(case)
        assert case.code_path in {ref.path for ref in finding.code}
        for ref in finding.code:
            assert ref.line <= len((CODE / ref.path).read_text().splitlines())


@pytest.mark.usefixtures("without_docker")
def test_two_right_fixes_of_three_pass(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    # It sends the last batch only when there are at least two people in it, and its test doesn't notice.
    nearly = {
        "path": "server/emailer.py",
        "old_text": "range(0, len(recipients) - BATCH_SIZE + 1, BATCH_SIZE)",
        "new_text": "range(0, len(recipients) - 1, BATCH_SIZE)",
    }
    weak = new_test(
        "from server import emailer\n\n\ndef test_it():\n    assert '- 1,' in open(emailer.__file__).read()\n"
    )
    model = playing(*right_steps("export"), *right_steps("slow"), [weak, ("edit_file", nearly)], [submit()])

    code = fix.main(["--results", str(tmp_path)], model=model)

    printed = capsys.readouterr().out
    assert "export   run 1/1  right: right" in printed
    assert "email    run 1/1  WRONG: the hidden test failed: " in printed
    assert "Passed: 2 of 3 bugs fixed, and it takes 2." in printed
    assert code == 0
    [saved] = tmp_path.glob("*-fix.json")
    runs = json.loads(saved.read_text())["results"]
    assert [run["right"] for run in runs] == [True, True, False]
    assert runs[0]["diff"].startswith("diff --git") and runs[0]["steps"] == 4


@pytest.mark.usefixtures("without_docker")
def test_one_right_fix_of_three_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    gives_up = submit(outcome="not_fixed", tests=[], explanation="No idea.")

    code = fix.main(
        ["--results", str(tmp_path)], model=playing(*right_steps("export"), [gives_up], [gives_up])
    )

    printed = capsys.readouterr().out
    assert "WRONG: The coding agent couldn't fix it: No idea." in printed
    assert "Failed: 1 of 3 bugs fixed, and it takes 2." in printed
    assert code == 1
