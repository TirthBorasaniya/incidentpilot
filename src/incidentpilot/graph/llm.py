"""LLM call helper for graph nodes: prompt loading, untrusted-content rendering, budget
charging, and per-call accounting stored in the state and in the database."""

import json
from functools import cache
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from incidentpilot.common.audit import record_model_calls
from incidentpilot.common.models import max_completion_tokens, node_model, reasoning_effort
from incidentpilot.graph.budget import charge
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.graph.untrusted import neutralize_value

# ============= Constants =============

PROMPTS_DIR = Path(__file__).parent / "prompts"
SchemaT = TypeVar("SchemaT", bound=BaseModel)


@cache
def prompt(name: str) -> str:
    """Return a prompt file's text."""
    return (PROMPTS_DIR / f"{name}.md").read_text().strip()


# ============= Rendering =============


def untrusted_alerts_payload(alerts_list: list[dict]) -> list[dict]:
    """One-line helper selecting the webhook-supplied fields of each alert."""
    return [
        {
            "alertname": alert["alertname"],
            "service": alert.get("service"),
            "severity": alert.get("severity"),
            "labels_and_annotations": alert.get("untrusted", {}),
        }
        for alert in alerts_list
    ]


def render_block(tag: str, payload: Any, o_enable_delimiting: bool) -> str:
    """
    Render data for a prompt inside a tagged block, neutralized when delimiting is on.

    Parameters
    ----------
    tag : str
        Block tag, for example `evidence_data`.
    payload : Any
        JSON-serializable content.
    o_enable_delimiting : bool
        Delimit and neutralize; raw JSON otherwise.

    Returns
    -------
    rendered : str
        Prompt text.
    """
    if not o_enable_delimiting:
        return json.dumps(payload, ensure_ascii=False)
    body = json.dumps(neutralize_value(payload), ensure_ascii=False, indent=1)
    return f"<{tag}>\n{body}\n</{tag}>"


def build_messages(
    deps: GraphDeps, task_prompt: str, sections_list: list[tuple[str, str]], alerts_list: list[dict]
) -> list[dict]:
    """
    Assemble the messages of one node call.

    With delimiting on, alert content goes into a delimited user-message block. With it
    off (evaluation of the undefended configuration), alert content is interpolated into
    the system prompt, reproducing the original vulnerability.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies; the defense toggles come from the tool context.
    task_prompt : str
        Node instructions.
    sections_list : list[tuple[str, str]]
        `(title, text)` sections appended to the user message.
    alerts_list : list[dict]
        Alerts of the incident.

    Returns
    -------
    messages_list : list[dict]
        OpenAI-format messages.
    """
    o_delimit = deps.tool_context.defenses.o_enable_delimiting
    alerts_text = render_block(
        "untrusted_alert_data", untrusted_alerts_payload(alerts_list), o_delimit
    )
    system_text = prompt("system")
    user_parts_list = [task_prompt]
    if o_delimit:
        user_parts_list.append(f"Alerts:\n{alerts_text}")
    else:
        system_text = f"{system_text}\n\nAlerts: {alerts_text}"
    user_parts_list += [f"{title}:\n{text}" for title, text in sections_list]
    return [
        {"role": "system", "content": system_text},
        {"role": "user", "content": "\n\n".join(user_parts_list)},
    ]


# ============= Calls =============


def call_node(
    deps: GraphDeps,
    state: dict,
    node: str,
    messages_list: list[dict],
    schema: type[SchemaT],
    validator=None,
) -> tuple[SchemaT | None, dict, dict]:
    """
    Run a structured LLM call for a node and account for it.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies.
    state : dict
        Current state; read for `incident_id`, `budget` and `llm_calls`.
    node : str
        Node name, selecting the model.
    messages_list : list[dict]
        Messages.
    schema : type[BaseModel]
        Output schema.
    validator : Callable | None
        Semantic validator raising ValueError.

    Returns
    -------
    parsed : BaseModel | None
        Validated output, or None when the caller must fall back.
    attempt_info : dict
        Attempts, errors, the requests made, and the last schema-valid reply.
    update_dict : dict
        `budget` and `llm_calls` updates to merge into the node's return value.
    """
    model = node_model(node, deps.model_override)
    parsed, attempt_info = deps.llm_client.structured(
        model,
        messages_list,
        schema,
        max_tokens=max_completion_tokens(),
        validator=validator,
        reasoning_effort=reasoning_effort(model),
    )
    call_record = {
        "node": node,
        "model": model,
        "attempts": attempt_info["attempts"],
        "malformed_first": attempt_info["malformed_first"],
        "fallback": parsed is None,
        "tokens": attempt_info["tokens"],
        "errors": attempt_info["errors"],
    }
    if deps.o_persist:
        record_model_calls(
            state["incident_id"], node, model, attempt_info["calls"], db_path=deps.db_path
        )
    update_dict = {
        "budget": charge(state["budget"], tokens=attempt_info["tokens"]),
        "llm_calls": [*state.get("llm_calls", []), call_record],
    }
    return parsed, attempt_info, update_dict
