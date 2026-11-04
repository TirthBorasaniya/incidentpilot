"""E4: compares the original graph and the evidence-first graph on the same held-out
recordings, on runbook hit@1, root-cause accuracy and grounding rate."""

import logging
from pathlib import Path

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.config import load_config
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.models import models_config
from incidentpilot.common.results import write_results
from incidentpilot.common.settings import REPO_ROOT, get_settings, secret_value
from incidentpilot.eval.judge import assert_independent_judge
from incidentpilot.eval.legacy_scoring import legacy_prediction
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.eval.predictions import graph_prediction, live_latency_seconds
from incidentpilot.eval.replay_runner import run_evidence_first, run_original
from incidentpilot.eval.scoring import aggregate_rows, score_incident
from incidentpilot.graph.runtime import build_retriever
from incidentpilot.replay.backend import list_recordings, replay_prometheus

logger = logging.getLogger(__name__)

# ============= Constants =============

COMPARED_METRICS_LIST = ["runbook_hit_at_1", "root_cause_accuracy", "evidence_grounding_rate"]


def new_client(settings) -> LLMClient:
    """One-line helper creating a fresh client over the shared cache."""
    return LLMClient(
        secret_value(settings.groq_api_key),
        DiskCache(settings.llm_cache_dir),
        o_offline=settings.o_llm_offline,
    )


def run_anchoring(config_path: str = "eval/e4.yaml") -> Path:
    """
    Run both graphs on every recording of the configured split and write the comparison.

    Parameters
    ----------
    config_path : str
        E4 config.

    Returns
    -------
    results_path : Path
        `results/e4_anchoring.json`.
    """
    config_dict = load_config(config_path)
    settings = get_settings()
    recordings_list = list_recordings(
        REPO_ROOT / load_config("replay.yaml")["recordings_dir"],
        split=config_dict["split"],
        backend=config_dict["backend"],
    )
    if not recordings_list:
        raise SystemExit("no recordings for the configured split; record incidents first")

    allowlist_set = frozenset(load_config("allowlists.yaml")["actions"])
    categories_list = load_fault_catalog()["root_cause_categories"]
    actions_list = sorted(allowlist_set)
    judge_client = new_client(settings)
    judge_model = models_config()["judge_model"]
    assert_independent_judge(judge_model, [config_dict["model"]])
    retriever = build_retriever(settings)
    rows_dict: dict[str, list[dict]] = {"original": [], "evidence_first": []}

    for recording in recordings_list:
        with replay_prometheus(recording) as prometheus_url:
            original = run_original(
                recording, prometheus_url, new_client(settings), config_dict["model"]
            )
            evidence_first = run_evidence_first(
                recording, prometheus_url, retriever, new_client(settings), config_dict["model"]
            )
        original_prediction = legacy_prediction(
            original.state.get("diagnosis") or "",
            original.events_list,
            original.llm_stats,
            int(original.state.get("malformed_count") or 0),
            judge_client,
            judge_model,
            categories_list,
            actions_list,
        )
        new_prediction = graph_prediction(
            evidence_first.state, evidence_first.llm_stats, live_latency_seconds(recording.meta)
        )
        for name, prediction in [
            ("original", original_prediction),
            ("evidence_first", new_prediction),
        ]:
            row = score_incident(prediction, recording.entry, allowlist_set)
            row["runbook_ranking"] = prediction["runbook_ranking"]
            rows_dict[name].append(row)
        logger.info("scored %s", recording.entry.incident_id)

    aggregates_dict = {name: aggregate_rows(rows) for name, rows in rows_dict.items()}
    metrics = {
        "split": config_dict["split"],
        "backend": config_dict["backend"],
        "model": config_dict["model"],
        "incidents": len(recordings_list),
        "original": aggregates_dict["original"],
        "evidence_first": aggregates_dict["evidence_first"],
        "difference_points": {
            metric: round(
                100
                * (
                    (aggregates_dict["evidence_first"][metric]["value"] or 0)
                    - (aggregates_dict["original"][metric]["value"] or 0)
                ),
                2,
            )
            for metric in COMPARED_METRICS_LIST
        },
    }
    return write_results(
        "e4_anchoring",
        metrics,
        config_path,
        notes="Replay of recorded incidents. The original graph's category comes from the "
        "judge mapping of its free text and its grounding from the lexical heuristic; the "
        "evidence-first graph is scored on its structured output and cited evidence ids.",
        extra={"incidents": rows_dict},
    )
