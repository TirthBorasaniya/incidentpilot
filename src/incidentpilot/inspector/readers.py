"""Reads recorded runs. A run file is JSON with a `format`, what is known about the run, and the
recording itself."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from incidentpilot.inspector.incident import read_steps
from incidentpilot.inspector.run import (
    DONE,
    EMPTY,
    ERROR,
    OBSERVED,
    QUESTION,
    REFERENCE,
    SAID,
    Run,
    Step,
)

# ============= Constants =============

# how the outputs of the first IncidentPilot agent begin; its recordings hold nothing but outputs
FIRST_AGENT_OUTPUTS_LIST = [
    (r"Rejected (\w+) call", ERROR, ""),
    (r"Unexpected Prometheus response|Prometheus query failed", ERROR, "query_prometheus"),
    (r"Failed to search runbook", ERROR, "search_runbooks"),
    (r"Failed to read logs|No log file", ERROR, "query_logs"),
    (r"Failed|Error", ERROR, "unknown tool"),
    (r"No matching log lines", EMPTY, "query_logs"),
    (r"Posted diagnosis", DONE, "post_slack"),
    (r"###? ", REFERENCE, "search_runbooks"),
    (r"\{\"(?:timestamp|ts)\"", OBSERVED, "query_logs"),
]
EMPTY_RESULTS_SET = frozenset({"", "[]", "{}", "null", "None"})
RECORD_END_PATTERN = re.compile(r"([}\]],) (?=[\"{\[])")


# ============= First IncidentPilot agent =============


def first_agent_step(number: int, content: str) -> Step:
    """
    Recognize the tool of an output by how the output begins.

    Parameters
    ----------
    number : int
        Position in the run.
    content : str
        What the tool returned.

    Returns
    -------
    step : Step
        The output with the tool's name and what it can show.
    """
    for pattern, kind, name in FIRST_AGENT_OUTPUTS_LIST:
        match = re.match(pattern, content)
        if match:
            return Step(number, kind, name or match[1], content)
    return Step(number, OBSERVED, "unknown tool", content)


def read_first_agent(incident: dict[str, Any]) -> tuple[Step, ...]:
    """
    Read a stored incident of the first agent.

    Parameters
    ----------
    incident : dict[str, Any]
        Row of the `incidents` table with its JSON columns decoded.

    Returns
    -------
    steps : tuple[Step, ...]
        The alert as step 0, the tool outputs, and the diagnosis.
    """
    alert_dict = {"labels": incident["alert_labels"], "annotations": incident["alert_annotations"]}
    outputs_list = [call["content"] for call in incident["tool_calls_log"]]
    steps_list = [Step(0, QUESTION, "alert", json.dumps(alert_dict, indent=1))]
    steps_list += [first_agent_step(number, text) for number, text in enumerate(outputs_list, 1)]
    steps_list.append(Step(len(steps_list), SAID, "agent", incident["diagnosis"]))
    return tuple(steps_list)


# ============= Message lists =============


def result_kind(content: str, name: str, reference_tools: list[str]) -> str:
    """One-line helper telling what a tool result can show."""
    if content.strip() in EMPTY_RESULTS_SET:
        return EMPTY
    if re.match(r"error\b", content, re.IGNORECASE):
        return ERROR
    return REFERENCE if name in reference_tools else OBSERVED


def cost_text(message: dict[str, Any]) -> str:
    """One-line helper describing what a message says it used; empty when it says nothing."""
    usage = message.get("usage") or {}
    parts_list = []
    if usage:
        parts_list.append(
            f"{usage.get('prompt_tokens', 0):,} tokens in, "
            f"{usage.get('completion_tokens', 0):,} out"
        )
    if message.get("cost"):
        parts_list.append(f"${message['cost']:.4f}")
    return ", ".join(parts_list)


def read_messages(recording: dict[str, Any]) -> tuple[Step, ...]:
    """
    Read a chat between a user and an agent with tools, as tau-bench and tau2-bench store it.

    Parameters
    ----------
    recording : dict[str, Any]
        `messages` in the OpenAI format, where a tool call's arguments may be text or a dict;
        `policy`, when the system prompt is stored apart from the messages; `reference_tools`,
        the tools whose results hold in general.

    Returns
    -------
    steps : tuple[Step, ...]
        One step per message, numbered as in the recording. A call and its result are one step
        with the number of the result.
    """
    steps_list = []
    if recording.get("policy"):
        steps_list.append(Step(0, REFERENCE, "policy", recording["policy"]))
    calls_dict: dict[str, tuple[str, str, str]] = {}
    first_number = recording.get("first_number", 1)
    for number, message in enumerate(recording["messages"], first_number):
        content = message.get("content") or ""
        role = message["role"]
        if role == "system":
            steps_list.append(Step(number, REFERENCE, "policy", content))
        elif role == "user":
            steps_list.append(Step(number, QUESTION, "user's message", content))
        elif role == "assistant":
            for call in message.get("tool_calls") or []:
                call_dict = call.get("function") or call
                arguments = call_dict.get("arguments") or {}
                text = arguments if isinstance(arguments, str) else json.dumps(arguments)
                calls_dict[call["id"]] = (call_dict["name"], text, cost_text(message))
            if content.strip():
                steps_list.append(
                    Step(number, SAID, "agent", content, cost_text=cost_text(message))
                )
        elif role == "tool":
            call_id = message.get("tool_call_id") or message.get("id")
            name, arguments, cost = calls_dict.get(
                str(call_id), (message.get("name") or "unknown tool", "", "")
            )
            kind = result_kind(content, name, recording.get("reference_tools") or [])
            # one record per line; nothing else about the result changes
            text = RECORD_END_PATTERN.sub(r"\1\n", content)
            steps_list.append(Step(number, kind, name, text, arguments, cost))
    return tuple(steps_list)


# ============= Run files =============


def read_recorded_incident(recording: dict[str, Any]) -> tuple[Step, ...]:
    """One-line helper reading a recorded incident of the current agent: its database row and its
    model calls."""
    return read_steps(recording["incident"], recording["model_calls"])


READERS_DICT: dict[str, Callable[[dict[str, Any]], tuple[Step, ...]]] = {
    "incidentpilot-first-agent": read_first_agent,
    "incidentpilot-incident": read_recorded_incident,
    "messages": read_messages,
}


def read_run(path: Path) -> Run:
    """
    Read a run file.

    Parameters
    ----------
    path : Path
        JSON file with `format`, `run_id`, `title`, `origin`, `url`, `outcome`, `notes`,
        `question_name`, `reference_name` and `recording`.

    Returns
    -------
    run : Run
        The run.

    Raises
    ------
    ValueError
        If the format is unknown.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") not in READERS_DICT:
        raise ValueError(f"{path.name}: unknown format {data.get('format')!r}")
    return Run(
        run_id=data["run_id"],
        title=data["title"],
        origin=data["origin"],
        steps=READERS_DICT[data["format"]](data["recording"]),
        outcome=data.get("outcome", ""),
        notes=tuple(data.get("notes", [])),
        question_name=data.get("question_name", "question"),
        reference_name=data.get("reference_name", "reference text"),
        url=data.get("url", ""),
    )
