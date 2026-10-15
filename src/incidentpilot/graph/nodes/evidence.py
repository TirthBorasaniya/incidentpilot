"""Nodes 2 and 3: gather evidence with deterministic templates and log reads for every
alert in the group, then summarize it with cited evidence ids."""

from datetime import datetime

from langchain_core.runnables import RunnableConfig

from incidentpilot.graph.budget import RESERVED_TOOL_CALLS_AFTER_GATHER, charge, tool_calls_left
from incidentpilot.graph.deps import GraphDeps, graph_deps
from incidentpilot.graph.llm import build_messages, call_node, prompt, render_block
from incidentpilot.graph.persist import audit, save_state
from incidentpilot.graph.schemas import Claim, EvidenceSummary
from incidentpilot.graph.validator import claim_errors
from incidentpilot.tools.evidence import collect_logs, collect_promql
from incidentpilot.tools.templates import alert_evidence_plan, render_template, templates_config

# ============= Constants =============

MAX_LOG_READS = 2
FALLBACK_FINDINGS = 4


def pin_clock(deps: GraphDeps, state: dict) -> None:
    """Pin the tool context to the incident's evaluation time, which survives resumes."""
    if state.get("eval_ts"):
        deps.tool_context.eval_ts = datetime.fromisoformat(state["eval_ts"])


def evidence_plan(alerts_list: list[dict], profile: str) -> tuple[list[str], list[str]]:
    """
    Merge the per-alert plans into one ordered template list and one log service list.

    Templates are interleaved by priority across alerts (first template of each alert,
    then the second, and so on) and deduplicated. Log services start with the services the
    alerts name, followed by the plans' services.

    Parameters
    ----------
    alerts_list : list[dict]
        Validated alerts of the group.
    profile : str
        Deployment profile.

    Returns
    -------
    template_ids_list : list[str]
        Ordered template ids.
    log_services_list : list[str]
        Ordered services.
    """
    plans_list = [alert_evidence_plan(alert["alertname"], profile) for alert in alerts_list]
    template_ids_list: list[str] = []
    depth = max((len(plan["templates"]) for plan in plans_list), default=0)
    for position in range(depth):
        for plan in plans_list:
            if (
                position < len(plan["templates"])
                and plan["templates"][position] not in template_ids_list
            ):
                template_ids_list.append(plan["templates"][position])
    log_services_list: list[str] = []
    candidates_list = [alert["service"] for alert in alerts_list] + [
        service for plan in plans_list for service in plan["log_services"]
    ]
    for service in candidates_list:
        if service and service not in log_services_list:
            log_services_list.append(service)
    return template_ids_list, log_services_list


# ============= Nodes =============


def gather_evidence(state: dict, config: RunnableConfig) -> dict:
    """
    Run the evidence plan within the gather share of the tool-call budget.

    Parameters
    ----------
    state : dict
        Current state with validated `alerts`.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `evidence_list`, `evidence_raw_dict`, `budget`.
    """
    deps = graph_deps(config)
    pin_clock(deps, state)
    context = deps.tool_context
    evidence_cfg = templates_config()["evidence"]
    template_ids_list, log_services_list = evidence_plan(state["alerts"], context.profile)

    gather_calls = max(tool_calls_left(state["budget"]) - RESERVED_TOOL_CALLS_AFTER_GATHER, 0)
    log_reads = min(MAX_LOG_READS, len(log_services_list), gather_calls)
    template_reads = gather_calls - log_reads

    evidence_list = list(state.get("evidence_list", []))
    raw_dict = dict(state.get("evidence_raw_dict", {}))
    calls_used = 0
    for template_id in template_ids_list[:template_reads]:
        collect_promql(context, render_template(template_id), evidence_list, raw_dict)
        calls_used += 1
    for service in log_services_list[:log_reads]:
        collect_logs(
            context,
            service,
            evidence_cfg["log_window_minutes"],
            evidence_cfg["log_lines_per_service"],
            evidence_list,
            raw_dict,
        )
        calls_used += 1

    update_dict = {
        "evidence_list": evidence_list,
        "evidence_raw_dict": raw_dict,
        "budget": charge(state["budget"], tool_calls=calls_used),
    }
    audit(deps, state["incident_id"], "evidence_gathered", detail={"items": len(evidence_list)})
    save_state(deps, {**state, **update_dict})
    return update_dict


def evidence_payload(evidence_list: list[dict]) -> list[dict]:
    """One-line helper reducing evidence items to what the LLM sees."""
    return [
        {"evidence_id": item["evidence_id"], "kind": item["kind"], "summary": item["summary"]}
        for item in evidence_list
    ]


def fallback_summary(evidence_list: list[dict]) -> dict:
    """Deterministic summary used when the LLM output fails validation twice."""
    findings_list = [
        Claim(text=item["summary"][:400], evidence_ids=[item["evidence_id"]])
        for item in evidence_list[:FALLBACK_FINDINGS]
    ]
    text = "; ".join(item["summary"] for item in evidence_list[:FALLBACK_FINDINGS])[:800]
    return EvidenceSummary(summary=text or "no evidence", findings=findings_list).model_dump()


def summarize_evidence(state: dict, config: RunnableConfig) -> dict:
    """
    Summarize the evidence with findings that cite evidence ids.

    Parameters
    ----------
    state : dict
        Current state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `evidence_summary`, `budget`, `llm_calls`.
    """
    deps = graph_deps(config)
    known_ids = {item["evidence_id"] for item in state["evidence_list"]}

    def check(summary: EvidenceSummary) -> None:
        errors_list = claim_errors(summary.findings, known_ids, "findings")
        if errors_list:
            raise ValueError("; ".join(errors_list))

    messages_list = build_messages(
        deps,
        prompt("summarize"),
        [
            (
                "Evidence",
                render_block(
                    "evidence_data",
                    evidence_payload(state["evidence_list"]),
                    deps.tool_context.defenses.o_enable_delimiting,
                ),
            )
        ],
        state["alerts"],
    )
    parsed, _, update_dict = call_node(
        deps, state, "summarize_evidence", messages_list, EvidenceSummary, check
    )
    update_dict["evidence_summary"] = (
        parsed.model_dump() if parsed is not None else fallback_summary(state["evidence_list"])
    )
    return update_dict
