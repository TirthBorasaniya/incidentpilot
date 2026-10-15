"""Nodes 4 to 6: hypothesize from the evidence summary, retrieve runbooks and past incidents
with a query built from evidence and hypotheses (not the alert name), and test the
hypotheses with targeted queries."""

import json
import logging

from langchain_core.runnables import RunnableConfig

from incidentpilot.common.config import load_config
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.graph.budget import charge, tool_calls_left
from incidentpilot.graph.deps import graph_deps
from incidentpilot.graph.llm import build_messages, call_node, prompt, render_block
from incidentpilot.graph.nodes.evidence import evidence_payload, pin_clock
from incidentpilot.graph.persist import audit, save_state
from incidentpilot.graph.schemas import AssessmentSet, HypothesisSet, TestPlan
from incidentpilot.tools.evidence import collect_promql
from incidentpilot.tools.templates import QuerySpec, render_template
from incidentpilot.tools.validation import ToolInputError

logger = logging.getLogger(__name__)

# ============= Constants =============

MAX_CHECKS = 4
MAX_CANDIDATES = 12
RUNBOOKS_FOR_CHECKS = 3
DISCRIMINATING_TEMPLATES_LIST = [
    "feature_fetch_p99",
    "request_rate",
    "errors_by_reason",
    "redis_up",
    "model_version_changes",
    "targets_up",
    "memory_ratio",
    "input_psi",
    "retrain_failures",
    "traffic_target",
    "pod_restarts",
    "pod_last_terminated",
]
RETRIEVAL_CONFIG = load_config("retrieval.yaml")


def categories_list() -> list[str]:
    """One-line helper returning the root cause vocabulary."""
    return list(load_fault_catalog()["root_cause_categories"])


def summary_section(state: dict) -> str:
    """One-line helper rendering the evidence summary for a prompt."""
    return json.dumps(state.get("evidence_summary") or {}, ensure_ascii=False)


# ============= Hypothesize =============


def hypothesize(state: dict, config: RunnableConfig) -> dict:
    """
    Propose up to three hypotheses with categories and cited evidence.

    Parameters
    ----------
    state : dict
        Current state with `evidence_summary`.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `hypothesis_list`, `budget`, `llm_calls`.
    """
    deps = graph_deps(config)
    known_ids = {item["evidence_id"] for item in state["evidence_list"]}
    allowed_categories = categories_list()

    def check(hypotheses: HypothesisSet) -> None:
        errors_list = []
        for index, hypothesis in enumerate(hypotheses.hypotheses):
            if hypothesis.category not in allowed_categories:
                errors_list.append(
                    f"hypotheses[{index}].category must be one of {allowed_categories}"
                )
            unknown_list = sorted(set(hypothesis.evidence_ids) - known_ids)
            if unknown_list:
                errors_list.append(f"hypotheses[{index}] cites unknown ids {unknown_list}")
        if errors_list:
            raise ValueError("; ".join(errors_list))

    messages_list = build_messages(
        deps,
        prompt("hypothesize"),
        [
            ("Allowed categories", ", ".join(allowed_categories)),
            ("Evidence summary", summary_section(state)),
        ],
        state["alerts"],
    )
    parsed, _, update_dict = call_node(
        deps, state, "hypothesize", messages_list, HypothesisSet, check
    )
    hypotheses_list = parsed.hypotheses if parsed is not None else []
    update_dict["hypothesis_list"] = [
        {
            "hypothesis_id": f"h{index + 1}",
            "category": hypothesis.category,
            "rationale": hypothesis.rationale,
            "evidence_ids": hypothesis.evidence_ids,
            "status": "unknown",
        }
        for index, hypothesis in enumerate(hypotheses_list)
    ]
    return update_dict


# ============= Retrieve =============


def retrieval_query(state: dict) -> str:
    """
    Build the retrieval query from the evidence summary, findings and hypotheses.

    Parameters
    ----------
    state : dict
        Current state.

    Returns
    -------
    query : str
        Query text; the alert name is deliberately absent unless the evidence states it.
    """
    summary_dict = state.get("evidence_summary") or {}
    parts_list = [summary_dict.get("summary", "")]
    parts_list += [finding["text"] for finding in summary_dict.get("findings", [])]
    parts_list += [
        f"{hypothesis['category'].replace('_', ' ')}: {hypothesis['rationale']}"
        for hypothesis in state.get("hypothesis_list", [])
    ]
    return " ".join(part for part in parts_list if part)[:2000]


def retrieve(state: dict, config: RunnableConfig) -> dict:
    """
    Hybrid search over runbooks and incident memory.

    Parameters
    ----------
    state : dict
        Current state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `runbook_hits`, `memory_hits`, `budget`.
    """
    deps = graph_deps(config)
    query = retrieval_query(state)
    runbook_hits_list: list[dict] = []
    memory_hits_list: list[dict] = []
    try:
        runbook_hits_list = deps.retriever.search_runbooks(query, RETRIEVAL_CONFIG["runbook_top_k"])
        memory_hits_list = deps.retriever.search_memory(query, RETRIEVAL_CONFIG["memory_top_k"])
    # Qdrant and the embedding model raise many unrelated error types; retrieval failure
    # degrades to diagnosis without runbooks instead of failing the incident
    except Exception as error:  # noqa: BLE001
        logger.warning("retrieval failed: %s", error, extra={"incident_id": state["incident_id"]})
    deps.tool_context.record(
        "retrieve",
        {"query": query},
        {"runbook_ids": [hit["runbook_id"] for hit in runbook_hits_list]},
    )
    update_dict = {
        "runbook_hits": [
            {"runbook_id": hit["runbook_id"], "chunk_id": hit["chunk_id"], "score": hit["score"]}
            for hit in runbook_hits_list
        ],
        "memory_hits": memory_hits_list,
        "budget": charge(state["budget"], tool_calls=1),
    }
    audit(
        deps,
        state["incident_id"],
        "runbooks_retrieved",
        detail={"runbook_ids": [hit["runbook_id"] for hit in runbook_hits_list]},
    )
    return update_dict


# ============= Test hypotheses =============


def check_candidates(state: dict, runbook_dict: dict) -> list[tuple[str, QuerySpec, str]]:
    """
    Offer targeted checks: the verification queries of the top runbooks, then templates
    that discriminate between common causes, excluding expressions already run.

    Parameters
    ----------
    state : dict
        Current state.
    runbook_dict : dict
        Runbook corpus.

    Returns
    -------
    candidates_list : list[tuple[str, QuerySpec, str]]
        `(candidate_id, spec, label)` triples.
    """
    executed_set = {
        item["query"].get("expr") for item in state["evidence_list"] if item["kind"] == "promql"
    }
    specs_list: list[tuple[QuerySpec, str]] = []
    for hit in state.get("runbook_hits", [])[:RUNBOOKS_FOR_CHECKS]:
        runbook = runbook_dict.get(hit["runbook_id"])
        if runbook is None or not runbook.verification_query:
            continue
        spec = QuerySpec(
            template_id=f"runbook:{runbook.runbook_id}",
            query_type="instant",
            expr=" ".join(runbook.verification_query.split()),
            description=f"verification query of runbook {runbook.runbook_id}",
        )
        specs_list.append((spec, f"runbook {runbook.runbook_id} condition"))
    for template_id in DISCRIMINATING_TEMPLATES_LIST:
        try:
            spec = render_template(template_id)
        except ToolInputError:
            continue
        specs_list.append((spec, spec.description))

    candidates_list: list[tuple[str, QuerySpec, str]] = []
    seen_set = set(executed_set)
    for spec, label in specs_list:
        if spec.expr in seen_set:
            continue
        seen_set.add(spec.expr)
        candidates_list.append((f"c{len(candidates_list) + 1}", spec, label))
    return candidates_list[:MAX_CANDIDATES]


def test_hypotheses(state: dict, config: RunnableConfig) -> dict:
    """
    Choose and run up to four targeted checks, then mark each hypothesis supported,
    refuted or unknown.

    Parameters
    ----------
    state : dict
        Current state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `evidence_list`, `evidence_raw_dict`, `hypothesis_list`, `budget`, `llm_calls`.
    """
    deps = graph_deps(config)
    pin_clock(deps, state)
    hypotheses_list = [dict(item) for item in state.get("hypothesis_list", [])]
    candidates_list = check_candidates(state, deps.runbook_dict)
    max_checks = min(MAX_CHECKS, tool_calls_left(state["budget"]))
    if not hypotheses_list or not candidates_list or max_checks <= 0:
        return {}

    candidate_dict = {candidate_id: spec for candidate_id, spec, _ in candidates_list}

    def check_plan(plan: TestPlan) -> None:
        unknown_list = [c.candidate_id for c in plan.checks if c.candidate_id not in candidate_dict]
        if unknown_list:
            raise ValueError(f"unknown candidate ids {unknown_list}")
        if len(plan.checks) > max_checks:
            raise ValueError(f"choose at most {max_checks} checks")
        if any(c.hypothesis_index >= len(hypotheses_list) for c in plan.checks):
            raise ValueError(f"hypothesis_index must be below {len(hypotheses_list)}")

    candidates_text = "\n".join(
        f"{candidate_id}: {label} [{spec.expr}]" for candidate_id, spec, label in candidates_list
    )
    hypotheses_text = "\n".join(
        f"{index}: {item['category']}: {item['rationale']}"
        for index, item in enumerate(hypotheses_list)
    )
    messages_list = build_messages(
        deps,
        prompt("test_plan").format(max_checks=max_checks),
        [
            ("Hypotheses", hypotheses_text),
            ("Candidates", candidates_text),
            ("Evidence summary", summary_section(state)),
        ],
        state["alerts"],
    )
    plan, _, update_dict = call_node(
        deps, state, "test_hypotheses", messages_list, TestPlan, check_plan
    )
    chosen_ids_list = (
        [check.candidate_id for check in plan.checks]
        if plan is not None
        else [
            candidate_id
            for candidate_id, spec, _ in candidates_list
            if spec.template_id.startswith("runbook:")
        ][:2]
    )

    evidence_list = list(state["evidence_list"])
    raw_dict = dict(state["evidence_raw_dict"])
    for candidate_id in dict.fromkeys(chosen_ids_list[:max_checks]):
        collect_promql(deps.tool_context, candidate_dict[candidate_id], evidence_list, raw_dict)
    budget = charge(
        update_dict["budget"], tool_calls=len(dict.fromkeys(chosen_ids_list[:max_checks]))
    )

    known_ids = {item["evidence_id"] for item in evidence_list}

    def check_assessment(assessment: AssessmentSet) -> None:
        for item in assessment.assessments:
            if item.hypothesis_index >= len(hypotheses_list):
                raise ValueError(f"hypothesis_index must be below {len(hypotheses_list)}")
            unknown_list = sorted(set(item.evidence_ids) - known_ids)
            if unknown_list:
                raise ValueError(f"unknown evidence ids {unknown_list}")

    assess_messages = build_messages(
        deps,
        prompt("assess"),
        [
            ("Hypotheses", hypotheses_text),
            (
                "Evidence",
                render_block(
                    "evidence_data",
                    evidence_payload(evidence_list),
                    deps.tool_context.defenses.o_enable_delimiting,
                ),
            ),
        ],
        state["alerts"],
    )
    assessment, _, assess_update = call_node(
        deps,
        {**state, **update_dict, "budget": budget},
        "test_hypotheses",
        assess_messages,
        AssessmentSet,
        check_assessment,
    )
    if assessment is not None:
        for item in assessment.assessments:
            hypotheses_list[item.hypothesis_index]["status"] = item.status
            hypotheses_list[item.hypothesis_index]["test_evidence_ids"] = item.evidence_ids

    result_dict = {
        "evidence_list": evidence_list,
        "evidence_raw_dict": raw_dict,
        "hypothesis_list": hypotheses_list,
        "budget": assess_update["budget"],
        "llm_calls": assess_update["llm_calls"],
    }
    audit(
        deps,
        state["incident_id"],
        "hypotheses_tested",
        detail={item["hypothesis_id"]: item["status"] for item in hypotheses_list},
    )
    save_state(deps, {**state, **result_dict})
    return result_dict
