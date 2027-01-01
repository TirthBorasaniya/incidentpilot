"""Reads an incident of the IncidentPilot agent from its database record and its model calls.

The steps hold what the model was given: the summary of each result, not the raw result, and the
runbook text as it stood in the prompt."""

import json
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from incidentpilot.inspector.run import (
    EMPTY,
    ERROR,
    OBSERVED,
    QUESTION,
    REFERENCE,
    SAID,
    Run,
    Step,
)
from incidentpilot.inspector.sources import HYPHENS_DICT
from incidentpilot.inspector.statements import split_sentences

# ============= Constants =============

TOOLS_DICT = {"promql": "query_prometheus", "log": "query_logs"}
EVIDENCE_ID_PATTERN = re.compile(r'"evidence_id": "([^"]+)"')
# sections at the end of a prompt that hold runbook text, with the name of their step
RUNBOOK_SECTIONS_DICT = {"Retrieved runbooks": "search_runbooks", "Runbook": "runbook"}
NO_RUNBOOKS = "none retrieved"
SCHEMA_START = "\n\nReply with a JSON object matching"
CHECKS_NODE = "test_hypotheses"
MAX_REASON_CHARS = 200
NOTES = (
    "The true cause. The database does not know whether the diagnosis is right.",
    "The raw results. The page shows the summary of each result that the model was given.",
)


# ============= Statements =============


def cite(text: str, evidence_ids: Sequence[str]) -> str:
    """
    Write each sentence of a text as an item with the evidence that the text cites.

    Parameters
    ----------
    text : str
        A claim, a finding or a rationale.
    evidence_ids : Sequence[str]
        Ids stored with it.

    Returns
    -------
    items : str
        One line per sentence. An id that the sentence names itself is not repeated.
    """
    lines_list = []
    for sentence in split_sentences(" ".join(text.split())):
        ids_list = [
            evidence_id
            for evidence_id in evidence_ids
            if not re.search(rf"\b{re.escape(evidence_id)}\b", sentence.translate(HYPHENS_DICT))
        ]
        lines_list.append(f"- {sentence}" + (f" ({', '.join(ids_list)})" if ids_list else ""))
    return "\n".join(lines_list)


def action_text(proposal: dict[str, Any]) -> str:
    """One-line helper writing an action with its parameters, when it has any."""
    params = proposal.get("params")
    return f"{proposal['action']} {json.dumps(params)}" if params else proposal["action"]


def said_texts(state: dict[str, Any]) -> list[tuple[str, str]]:
    """
    Write what the agent stated, in the order of its model calls.

    Parameters
    ----------
    state : dict[str, Any]
        `state_json` of the incident.

    Returns
    -------
    texts_list : list[tuple[str, str]]
        Graph node and text. The choice of the checks has no text, because the checks show it. A
        node that the incident never reached is left out.
    """
    texts_list = []
    summary = state.get("evidence_summary")
    if summary:
        findings = [cite(item["text"], item["evidence_ids"]) for item in summary["findings"]]
        text = "\n".join(["SUMMARY:", cite(summary["summary"], []), "FINDINGS:", *findings])
        texts_list.append(("summarize_evidence", text))
    hypotheses_list = state.get("hypothesis_list") or []
    rationales = [
        cite(f"{item['category']}: {item['rationale']}", item["evidence_ids"])
        for item in hypotheses_list
    ]
    texts_list.append(("hypothesize", "\n".join(["HYPOTHESES:", *(rationales or ["- none"])])))
    texts_list.append((CHECKS_NODE, ""))
    results = [
        cite(f"{item['category']}: {item['status']}", item.get("test_evidence_ids") or [])
        for item in hypotheses_list
    ]
    texts_list.append((CHECKS_NODE, "\n".join(["AFTER THE CHECKS:", *results])))
    diagnosis = state.get("diagnosis")
    if diagnosis:
        claims = [cite(item["text"], item["evidence_ids"]) for item in diagnosis["claims"]]
        head = (
            f"- {diagnosis['root_cause_category']}, {diagnosis['confidence']} confidence, "
            f"runbook {diagnosis['runbook_id']}"
        )
        parts_list = ["DIAGNOSIS:", head, cite(diagnosis["summary"], []), "CLAIMS:", *claims]
        texts_list.append(("diagnose", "\n".join(parts_list)))
    proposal = state.get("proposal")
    if proposal:
        head = f"- {action_text(proposal)}"
        text = "\n".join(["PROPOSAL:", head, cite(proposal["rationale"], [])])
        texts_list.append(("propose", text))
    return texts_list


# ============= Steps =============


def used_text(calls_list: list[dict[str, Any]]) -> str:
    """
    Describe what the attempts of one model call used.

    Parameters
    ----------
    calls_list : list[dict[str, Any]]
        Rows of `model_calls` for one call, one per attempt.

    Returns
    -------
    text : str
        Tokens and seconds of all attempts, and why a reply was rejected. When none was accepted,
        the statements are the program's own.
    """
    usage_list = [call.get("usage") or {} for call in calls_list]
    tokens_in = sum(usage.get("prompt_tokens") or 0 for usage in usage_list)
    tokens_out = sum(usage.get("completion_tokens") or 0 for usage in usage_list)
    seconds = sum(call.get("seconds") or 0 for call in calls_list)
    text = f"{tokens_in:,} tokens in, {tokens_out:,} out, {seconds:.1f} s"
    errors_list = [" ".join(call["error"].split()) for call in calls_list if call.get("error")]
    if not errors_list:
        return text
    o_accepted = len(errors_list) < len(calls_list)
    result = "first reply rejected" if o_accepted else "text by the program, every reply rejected"
    return f"{text}; {result}: {errors_list[0][:MAX_REASON_CHARS]}"


def prompt_section(prompt: str, title: str) -> str:
    """One-line helper returning the last section of a prompt when it has this title."""
    _, found, rest = prompt.rpartition(f"\n\n{title}:\n")
    return rest.split(SCHEMA_START)[0].strip() if found else ""


def alert_text(incident: dict[str, Any], state: dict[str, Any]) -> str:
    """One-line helper returning the alerts with the fields that the model is given."""
    alerts_list = state.get("alerts") or [
        {
            "alertname": incident["alert_name"],
            "untrusted": {
                "labels": incident.get("alert_labels") or {},
                "annotations": incident.get("alert_annotations") or {},
            },
        }
    ]
    return json.dumps(
        [
            {key: alert[key] for key in ("alertname", "service", "severity") if key in alert}
            | (alert.get("untrusted") or {})
            for alert in alerts_list
        ],
        indent=1,
        ensure_ascii=False,
    )


def evidence_step(number: int, item: dict[str, Any], raw: Any, cost_text: str) -> Step:
    """
    Build the step of an evidence item.

    Parameters
    ----------
    number : int
        Position in the run.
    item : dict[str, Any]
        Item of `evidence_list`.
    raw : Any
        Its raw result: a list, or a dict with an `error`.
    cost_text : str
        What the model call that chose it used.

    Returns
    -------
    step : Step
        The summary that the model was given, with the query.
    """
    kind = OBSERVED
    if isinstance(raw, dict) and "error" in raw:
        kind = ERROR
    elif raw == []:
        kind = EMPTY
    query = ", ".join(f"{name}: {value}" for name, value in item["query"].items() if value)
    name = TOOLS_DICT.get(item["kind"], item["kind"])
    return Step(number, kind, name, item["summary"], query, cost_text, item["evidence_id"])


def read_steps(incident: dict[str, Any], calls_list: list[dict[str, Any]]) -> tuple[Step, ...]:
    """
    Order the evidence, the runbooks and the statements by the model calls that had them.

    Parameters
    ----------
    incident : dict[str, Any]
        Row of the `incidents` table with its JSON columns decoded.
    calls_list : list[dict[str, Any]]
        Its rows of `model_calls` in order.

    Returns
    -------
    steps : tuple[Step, ...]
        The alert as step 0. An evidence item stands before the first call whose prompt has it.
    """
    state = incident.get("state_json") or {}
    raw_dict = state.get("evidence_raw_dict") or {}
    waiting_dict = {item["evidence_id"]: item for item in state.get("evidence_list") or []}
    steps_list = [Step(0, QUESTION, "alert", alert_text(incident, state))]
    texts_list = said_texts(state)
    choice_text = ""

    def add_evidence(evidence_id: str) -> None:
        nonlocal choice_text
        item = waiting_dict.pop(evidence_id)
        raw = raw_dict.get(item["raw_ref"])
        steps_list.append(evidence_step(len(steps_list), item, raw, choice_text))
        choice_text = ""

    attempts_list: list[list[dict[str, Any]]] = []
    for call in calls_list:
        if call["attempt"] == 1:
            attempts_list.append([])
        attempts_list[-1].append(call)
    for attempts in attempts_list:
        node, prompt = attempts[0]["node"], attempts[0]["messages"][-1]["content"]
        for evidence_id in EVIDENCE_ID_PATTERN.findall(prompt):
            if evidence_id in waiting_dict:
                add_evidence(evidence_id)
        for title, name in RUNBOOK_SECTIONS_DICT.items():
            section = prompt_section(prompt, title)
            if section and section != NO_RUNBOOKS:
                steps_list.append(Step(len(steps_list), REFERENCE, name, section))
        text = next((text for name, text in texts_list if name == node), None)
        if text is None:
            continue
        texts_list.remove((node, text))
        if text:
            used = used_text(attempts)
            steps_list.append(Step(len(steps_list), SAID, "agent", text, cost_text=used))
        else:
            choice_text = used_text(attempts)
    for evidence_id in list(waiting_dict):
        add_evidence(evidence_id)
    return tuple(steps_list)


# ============= Incident =============


def outcome_text(incident: dict[str, Any], state: dict[str, Any]) -> str:
    """One-line helper telling how the incident ended, as far as the database knows."""
    parts_list = [f"Status {incident.get('status')}."]
    if diagnosis := state.get("diagnosis"):
        parts_list.append(
            f"Diagnosis {diagnosis['root_cause_category']}, {diagnosis['confidence']} confidence."
        )
    if proposal := state.get("proposal"):
        o_escalated = proposal["action"] == "escalate"
        reason = f": {proposal['rationale'].rstrip('.')}" if o_escalated else ""
        parts_list.append(f"Proposed {action_text(proposal)}{reason}.")
    if approval := state.get("approval"):
        parts_list.append(f"Decision {approval.get('decision')}.")
    if execution := state.get("execution"):
        parts_list.append("Executed." if execution.get("ok") else "Not executed, or it failed.")
    if verification := state.get("verification"):
        parts_list.append("Recovered." if verification.get("recovered") else "Not recovered.")
    return " ".join(parts_list)


def read_incident(incident: dict[str, Any], calls_list: list[dict[str, Any]]) -> Run:
    """
    Read an incident of the current agent.

    Parameters
    ----------
    incident : dict[str, Any]
        Row of the `incidents` table with its JSON columns decoded.
    calls_list : list[dict[str, Any]]
        Its rows of `model_calls` in order.

    Returns
    -------
    run : Run
        The run.
    """
    started = incident.get("first_alert_at") or incident.get("created_at")
    day = f", {datetime.fromisoformat(started):%d %B %Y}".replace(", 0", ", ") if started else ""
    tokens = sum((call.get("usage") or {}).get("total_tokens") or 0 for call in calls_list)
    models = " and ".join(dict.fromkeys(call["model"] for call in calls_list))
    used = f" {models}, {len(calls_list)} calls, {tokens:,} tokens." if calls_list else ""
    return Run(
        run_id=incident["id"],
        title=f"IncidentPilot: {incident['alert_name']}{day}",
        origin=f"IncidentPilot, incident {incident['id']}.{used}",
        steps=read_steps(incident, calls_list),
        outcome=outcome_text(incident, incident.get("state_json") or {}),
        notes=NOTES,
        question_name="alert",
        reference_name="runbook",
    )
