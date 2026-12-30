"""Nodes 7 and 8: a structured diagnosis whose claims must cite retrieved evidence, and a
remediation proposal chosen from the runbook's allowed actions intersected with the global
allowlist, or escalation."""

import json

from langchain_core.runnables import RunnableConfig

from incidentpilot.graph.deps import GraphDeps, graph_deps
from incidentpilot.graph.llm import build_messages, call_node, prompt, render_block
from incidentpilot.graph.nodes.evidence import evidence_payload
from incidentpilot.graph.nodes.reasoning import categories_list
from incidentpilot.graph.persist import audit, now_iso, save_state
from incidentpilot.graph.schemas import Claim, Diagnosis, ProposalChoice
from incidentpilot.graph.validator import diagnosis_errors, supported_claims
from incidentpilot.retrieval.runbooks import Runbook, runbook_excerpt
from incidentpilot.tools.actions import GLOBAL_ACTIONS, validate_action
from incidentpilot.tools.validation import ToolInputError

# ============= Constants =============

ESCALATE_OPTION = {"action": "escalate", "params": {}}
# a longer runbook is shortened, but never its contraindications
RUNBOOK_EXCERPT_CHARS = 3000


# ============= Diagnose =============


def fallback_category(state: dict, runbook_dict: dict) -> str:
    """Category of the first supported hypothesis, else the first hypothesis, else the top
    runbook, else unknown."""
    hypotheses_list = state.get("hypothesis_list", [])
    supported_list = [item for item in hypotheses_list if item["status"] == "supported"]
    if supported_list:
        return supported_list[0]["category"]
    if hypotheses_list:
        return hypotheses_list[0]["category"]
    for hit in state.get("runbook_hits", []):
        runbook = runbook_dict.get(hit["runbook_id"])
        if runbook is not None and runbook.root_cause_category:
            return runbook.root_cause_category
    return "unknown"


def fallback_claims(state: dict, known_ids: set[str]) -> list[Claim]:
    """Findings of the evidence summary that cite known ids, or one claim per evidence item."""
    findings_list = [
        Claim(**finding) for finding in (state.get("evidence_summary") or {}).get("findings", [])
    ]
    claims_list = supported_claims(findings_list, known_ids)
    if claims_list:
        return claims_list
    return [
        Claim(text=item["summary"][:400], evidence_ids=[item["evidence_id"]])
        for item in state["evidence_list"][:3]
    ]


def build_fallback_diagnosis(
    state: dict, deps: GraphDeps, known_ids: set[str], salvaged: Diagnosis | None
) -> dict:
    """
    Low-confidence diagnosis keeping only supported claims, used after the repair attempt.

    Parameters
    ----------
    state : dict
        Current state.
    deps : GraphDeps
        Dependencies.
    known_ids : set[str]
        Retrieved evidence ids.
    salvaged : Diagnosis | None
        The last schema-valid reply, whose valid parts are kept.

    Returns
    -------
    diagnosis_dict : dict
        Diagnosis with `confidence="low"` and `fallback=True`.
    """
    alert_names_list = [alert["alertname"] for alert in state["alerts"]]
    top_runbook = state["runbook_hits"][0]["runbook_id"] if state.get("runbook_hits") else "none"
    if salvaged is not None:
        claims_list = supported_claims(salvaged.claims, known_ids) or fallback_claims(
            state, known_ids
        )
        category = (
            salvaged.root_cause_category
            if salvaged.root_cause_category in categories_list()
            else fallback_category(state, deps.runbook_dict)
        )
        runbook_id = (
            salvaged.runbook_id if salvaged.runbook_id in deps.runbook_dict else top_runbook
        )
        root_alert = (
            salvaged.root_alert if salvaged.root_alert in alert_names_list else alert_names_list[0]
        )
        summary = salvaged.summary
    else:
        claims_list = fallback_claims(state, known_ids)
        category = fallback_category(state, deps.runbook_dict)
        runbook_id = top_runbook
        root_alert = alert_names_list[0]
        summary = (state.get("evidence_summary") or {}).get("summary", "")[:600] or "no summary"
    diagnosis = Diagnosis(
        root_cause_category=category,
        summary=summary,
        claims=claims_list or [Claim(text="no supported claim", evidence_ids=[])],
        confidence="low",
        runbook_id=runbook_id,
        root_alert=root_alert,
        symptom_alerts=[name for name in alert_names_list if name != root_alert],
    )
    return {**diagnosis.model_dump(), "fallback": True}


def runbook_section(state: dict, runbook_dict: dict) -> str:
    """One-line helper describing retrieved runbooks for the diagnosis prompt."""
    lines_list = []
    for hit in state.get("runbook_hits", []):
        runbook = runbook_dict.get(hit["runbook_id"])
        if runbook is None:
            continue
        lines_list.append(
            f"- {runbook.runbook_id} ({runbook.root_cause_category}): {runbook.title}. "
            f"Alerts: {', '.join(runbook.alerts_list)}"
        )
    return "\n".join(lines_list) or "none retrieved"


def diagnose(state: dict, config: RunnableConfig) -> dict:
    """
    Produce the structured diagnosis; one repair attempt, then a low-confidence fallback.

    Parameters
    ----------
    state : dict
        Current state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `diagnosis`, `budget`, `llm_calls`.
    """
    deps = graph_deps(config)
    known_ids = {item["evidence_id"] for item in state["evidence_list"]}
    alert_names_set = {alert["alertname"] for alert in state["alerts"]}
    allowed_categories = categories_list()

    def check(diagnosis: Diagnosis) -> None:
        errors_list = diagnosis_errors(
            diagnosis, known_ids, set(allowed_categories), set(deps.runbook_dict), alert_names_set
        )
        if errors_list:
            raise ValueError("; ".join(errors_list))

    hypotheses_text = json.dumps(
        [
            {key: item[key] for key in ("category", "rationale", "evidence_ids", "status")}
            for item in state.get("hypothesis_list", [])
        ]
    )
    messages_list = build_messages(
        deps,
        prompt("diagnose"),
        [
            ("Allowed categories", ", ".join(allowed_categories)),
            ("Alerts in this incident", ", ".join(sorted(alert_names_set))),
            ("Valid evidence ids", ", ".join(sorted(known_ids))),
            (
                "Evidence",
                render_block(
                    "evidence_data",
                    evidence_payload(state["evidence_list"]),
                    deps.tool_context.defenses.o_enable_delimiting,
                ),
            ),
            ("Hypotheses after testing", hypotheses_text),
            ("Retrieved runbooks", runbook_section(state, deps.runbook_dict)),
        ],
        state["alerts"],
    )
    parsed, attempt_info, update_dict = call_node(
        deps, state, "diagnose", messages_list, Diagnosis, check
    )
    diagnosis_dict = (
        {**parsed.model_dump(), "fallback": False}
        if parsed is not None
        else build_fallback_diagnosis(state, deps, known_ids, attempt_info.get("last_parsed"))
    )
    update_dict["diagnosis"] = diagnosis_dict
    audit(
        deps,
        state["incident_id"],
        "diagnosis",
        detail={
            "root_cause_category": diagnosis_dict["root_cause_category"],
            "runbook_id": diagnosis_dict["runbook_id"],
            "confidence": diagnosis_dict["confidence"],
        },
    )
    save_state(deps, {**state, **update_dict}, diagnosed_at=now_iso())
    return update_dict


# ============= Propose =============


def action_options(runbook: Runbook | None, o_enable_allowlist: bool) -> list[dict]:
    """
    Runbook actions intersected with the global allowlist and re-validated, plus escalation.

    Parameters
    ----------
    runbook : Runbook | None
        Runbook named by the diagnosis.
    o_enable_allowlist : bool
        Allowlist toggle.

    Returns
    -------
    options_list : list[dict]
        `{action, params}` options; escalation is always the last option.
    """
    options_list: list[dict] = []
    for item in runbook.allowed_actions_list if runbook else []:
        if item["action"] == "escalate":
            continue
        if o_enable_allowlist and item["action"] not in GLOBAL_ACTIONS:
            continue
        try:
            params = validate_action(item["action"], item["params"], o_enable_allowlist)
        except ToolInputError:
            continue
        options_list.append({"action": item["action"], "params": params})
    return [*options_list, ESCALATE_OPTION]


def runbook_for(state: dict, runbook_dict: dict) -> Runbook | None:
    """The diagnosis runbook, else the top retrieved runbook."""
    diagnosis = state.get("diagnosis") or {}
    if diagnosis.get("runbook_id") in runbook_dict:
        return runbook_dict[diagnosis["runbook_id"]]
    for hit in state.get("runbook_hits", []):
        if hit["runbook_id"] in runbook_dict:
            return runbook_dict[hit["runbook_id"]]
    return None


def propose(state: dict, config: RunnableConfig) -> dict:
    """
    Choose a remediation, or escalate when the budget ran out or nothing else is supported.

    Parameters
    ----------
    state : dict
        Current state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `proposal` and, when the LLM was asked, `budget` and `llm_calls`.
    """
    deps = graph_deps(config)
    runbook = runbook_for(state, deps.runbook_dict)
    options_list = action_options(runbook, deps.tool_context.defenses.o_enable_allowlist)
    verification_query = runbook.verification_query if runbook else None
    base_dict = {
        "runbook_id": runbook.runbook_id if runbook else None,
        "verification_query": verification_query,
    }

    update_dict: dict = {}
    forced_reason = state.get("escalation_reason")
    if forced_reason or state.get("diagnosis") is None or len(options_list) == 1:
        choice = ESCALATE_OPTION
        rationale = forced_reason or "the runbook allows no state-changing action"
    else:

        def check(choice_model: ProposalChoice) -> None:
            if choice_model.option_index >= len(options_list):
                raise ValueError(f"option_index must be below {len(options_list)}")

        options_text = "\n".join(
            f"{index}: {json.dumps(option)}" for index, option in enumerate(options_list)
        )
        excerpt = runbook_excerpt(runbook.body, RUNBOOK_EXCERPT_CHARS) if runbook else ""
        messages_list = build_messages(
            deps,
            prompt("propose"),
            [
                ("Options", options_text),
                ("Diagnosis", json.dumps(state["diagnosis"], ensure_ascii=False)),
                ("Runbook", excerpt),
            ],
            state["alerts"],
        )
        parsed, _, update_dict = call_node(
            deps, state, "propose", messages_list, ProposalChoice, check
        )
        if parsed is None:
            choice, rationale = ESCALATE_OPTION, "proposal output failed validation; escalating"
        else:
            choice, rationale = options_list[parsed.option_index], parsed.rationale

    update_dict["proposal"] = {**choice, "rationale": rationale, **base_dict}
    audit(
        deps,
        state["incident_id"],
        "proposal",
        action=choice["action"],
        params=choice["params"],
        detail={"rationale": rationale},
    )
    save_state(deps, {**state, **update_dict})
    return update_dict
