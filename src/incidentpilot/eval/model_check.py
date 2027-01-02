"""Checks that a served model can work for the agent, before an evaluation spends an hour on it. A
server can be ready while its kernels return noise, or while its JSON mode starts before the model
has reasoned."""

from pydantic import BaseModel

from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.models import max_completion_tokens, reasoning_effort

# ============= Constants =============

# easy for every model that the agent can use, and noise does not answer them by chance
QUESTIONS = {
    "Three replicas share 27 requests a second evenly. How many does each one get?": 9,
    "A queue holds 120 items and loses 8 a second. After how many seconds is it empty?": 15,
    "An alert fired at 14:50 and ended at 15:15. How many minutes did it last?": 25,
}
SHOWN_CHARS = 200


class Number(BaseModel):
    """The answer to one question."""

    number: int


# ============= Check =============


def model_problem(client: LLMClient, model: str) -> str | None:
    """
    Ask simple questions the way the agent asks: in JSON mode, with its limits, and with a schema.

    Parameters
    ----------
    client : LLMClient
        Client of the server, with an empty cache.
    model : str
        Model id.

    Returns
    -------
    problem : str | None
        What is wrong, or None when most answers are right and the model reasons before it
        answers, if the agent lets it.
    """
    right_count = 0
    o_reasoned = False
    replies_list: list[str] = []
    for question, number in QUESTIONS.items():
        answer, attempt_info = client.structured(
            model,
            [
                {"role": "system", "content": "You answer questions about a service."},
                {"role": "user", "content": question},
            ],
            Number,
            max_tokens=max_completion_tokens(),
            reasoning_effort=reasoning_effort(model),
        )
        right_count += answer is not None and answer.number == number
        for call in attempt_info["calls"]:
            details = (call.get("usage") or {}).get("completion_tokens_details") or {}
            o_reasoned = o_reasoned or bool(details.get("reasoning_tokens"))
        last_call = attempt_info["calls"][-1]
        replies_list.append(str(last_call.get("reply") or last_call.get("error"))[:SHOWN_CHARS])

    if right_count * 2 <= len(QUESTIONS):
        return f"{right_count} of {len(QUESTIONS)} simple answers are right: {replies_list}"
    if reasoning_effort(model) and not o_reasoned:
        return "the model answers without reasoning, so the JSON mode starts too early"
    return None
