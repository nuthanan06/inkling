"""A stand-in for the coding agent's model: it plays a list of replies, one per step."""

from __future__ import annotations

from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from evals.cases import HIDDEN
from tests.portal import FIXES

Call = tuple[str, dict[str, Any]]


def submit(**changes: Any) -> Call:
    fix: dict[str, Any] = {
        "outcome": "fixed",
        "tests": ["tests/test_new.py"],
        "title": "Fix the bug",
        "cause": "The code was wrong.",
        "explanation": "It's right now.",
        "no_test": None,
        "risks": "Nothing else uses it.",
    }
    return "submit_fix", fix | changes


def edits(name: str) -> list[Call]:
    return [
        ("edit_file", {"path": path, "old_text": wrong, "new_text": right})
        for path, wrong, right in FIXES[name]
    ]


def new_test(text: str) -> Call:
    return "create_file", {"path": "tests/test_new.py", "text": text}


def right_steps(name: str) -> list[list[Call]]:
    """What a good run does. Its test stands in for one the agent would write."""
    test = (HIDDEN / f"test_{name}.py").read_text()
    return [[new_test(test)], [("run_tests", {})], [*edits(name), ("run_tests", {})], [submit()]]


def playing(*steps: list[Call]) -> FunctionModel:
    """A model that makes each step's calls in turn. `model.seen` has what it was last sent."""
    left = list(steps)

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        return ModelResponse(parts=[ToolCallPart(name, args) for name, args in left.pop(0)])

    seen: list[list[ModelMessage]] = []
    model = FunctionModel(turn)
    model.seen = seen  # type: ignore[attr-defined]
    return model
