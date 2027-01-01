"""Answers the agent's requests in the format of the Groq API without a model. Every answer is valid
and knows nothing: it takes the first option that the prompt offers. It serves to rehearse a
recording, and its answers say nothing about the agent."""

import json
import re
import time

import uvicorn
from fastapi import FastAPI

from sandbox.common.env import env_int

# ============= Constants =============

PORT = env_int("MODEL_STAND_IN_PORT", 8099, 1, 65535)
SCHEMA_START = "matching this JSON schema:\n"
TEXT = "Written by a stand-in that has read nothing."
CHARS_PER_TOKEN = 4


# ============= Answers =============


def first(pattern: str, text: str, default: str) -> str:
    """One-line helper returning the first group that a pattern finds in a text."""
    match = re.search(pattern, text, re.MULTILINE)
    return match[1] if match else default


def answer(prompt: str) -> dict:
    """
    Fill the schema at the end of a prompt with the first values that the prompt offers.

    Parameters
    ----------
    prompt : str
        Last message of a request of the agent.

    Returns
    -------
    answer_dict : dict
        An object that the agent accepts.
    """
    body, _, schema = prompt.partition(SCHEMA_START)
    evidence_ids = [first(r"\b(ev-\d+)\b", body, "ev-1")]
    category = first(r"^Allowed categories:\n([a-z_]+)", body, "unknown")
    return {
        "EvidenceSummary": {
            "summary": TEXT,
            "findings": [{"text": TEXT, "evidence_ids": evidence_ids}],
        },
        "HypothesisSet": {
            "hypotheses": [{"category": category, "rationale": TEXT, "evidence_ids": evidence_ids}]
        },
        "TestPlan": {"checks": [{"candidate_id": "c1", "hypothesis_index": 0}]},
        "AssessmentSet": {
            "assessments": [
                {"hypothesis_index": 0, "status": "unknown", "evidence_ids": evidence_ids}
            ]
        },
        "Diagnosis": {
            "root_cause_category": category,
            "summary": TEXT,
            "claims": [{"text": TEXT, "evidence_ids": evidence_ids}],
            "confidence": "low",
            "runbook_id": first(r"^- ([a-z0-9-]+) \(", body, "serving-latency-spike"),
            "root_alert": first(r"^Alerts in this incident:\n(\w+)", body, "unknown"),
            "symptom_alerts": [],
        },
        "ProposalChoice": {"option_index": 0, "rationale": TEXT},
    }[json.loads(schema)["title"]]


# ============= Application =============

app = FastAPI()


@app.post("/openai/v1/chat/completions")
def complete(request: dict) -> dict:
    """Answer one request in the format of a chat completion."""
    prompt = request["messages"][-1]["content"]
    content = json.dumps(answer(prompt))
    tokens_in, tokens_out = len(prompt) // CHARS_PER_TOKEN, len(content) // CHARS_PER_TOKEN
    return {
        "id": "stand-in",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request["model"],
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
        },
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
