"""Tests of the questions that a served model has to answer before an evaluation."""

import json

import pytest

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.eval.model_check import QUESTIONS, model_problem

pytestmark = pytest.mark.unit

MODEL = "openai/gpt-oss-20b"


def problem_with(tmp_path, answer, reasoning_tokens: int = 12) -> str | None:
    """Ask a server that replies with `answer(number)`, where number is the right answer."""

    def complete(**request) -> dict:
        assert request["response_format"] == {"type": "json_object"}
        assert request["reasoning_effort"] == "low"
        question = request["messages"][1]["content"]
        number = next(number for text, number in QUESTIONS.items() if question.startswith(text))
        return {
            "choices": [{"message": {"content": answer(number)}, "finish_reason": "stop"}],
            "usage": {"completion_tokens_details": {"reasoning_tokens": reasoning_tokens}},
        }

    return model_problem(LLMClient(None, DiskCache(tmp_path), completion_fn=complete), MODEL)


def test_a_model_that_reasons_and_is_mostly_right_can_work(tmp_path):
    """One wrong answer is no reason to stop an evaluation."""
    problem = problem_with(
        tmp_path, lambda number: json.dumps({"number": 0 if number == 9 else number})
    )
    assert problem is None


@pytest.mark.parametrize(
    ("reply", "shown"),
    [
        ("!!!!!!!!", "!!!!!!!!"),
        ('{"number": 120120, "],": -1}', "120120"),
        (None, "Invalid JSON"),
    ],
)
def test_noise_is_named_with_the_replies(tmp_path, reply, shown):
    """Kernels that do not fit the GPU return text like this, and the server still runs."""
    problem = problem_with(tmp_path, lambda number: reply)
    assert problem.startswith("0 of 3 simple answers are right")
    assert shown in problem


def test_a_json_mode_that_leaves_no_room_to_reason_is_a_problem(tmp_path):
    """The answers to simple questions are right even then, those to the agent's are not."""
    problem = problem_with(tmp_path, lambda number: json.dumps({"number": number}), 0)
    assert "JSON mode" in problem
