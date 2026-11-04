"""Incident benchmark on replay: every compared model runs the evidence-first graph on the same
recorded incidents, is scored against the fault manifest with deterministic code, and the
default model is chosen by a fixed rule."""

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from incidentpilot.common.config import load_config
from incidentpilot.common.models import models_config
from incidentpilot.common.results import write_results
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.clients import new_client
from incidentpilot.eval.grouping import aggregate_grouping, score_grouping
from incidentpilot.eval.predictions import graph_prediction
from incidentpilot.eval.replay_runner import run_evidence_first
from incidentpilot.eval.scoring import aggregate_by_fault, aggregate_rows, score_incident
from incidentpilot.graph.correlation import load_topology
from incidentpilot.graph.runtime import build_retriever
from incidentpilot.replay.backend import list_recordings, replay_prometheus

logger = logging.getLogger(__name__)

# ============= Constants =============

ACCURACY_TOLERANCE = 1e-9
LATENCY_NOTE = (
    "alert_to_diagnosis_seconds on replay is the sum of the model's response times for the "
    "incident, as measured when each response was first obtained; evidence queries on replay "
    "are local and excluded, so the figure compares models rather than the live pipeline."
)


# ============= Default model selection =============


def select_default_model(
    per_model_dict: dict[str, dict], metric: str = "root_cause_accuracy", gap_points: float = 5.0
) -> dict | None:
    """
    Pick the cheapest model whose accuracy is within a gap of the best.

    Parameters
    ----------
    per_model_dict : dict[str, dict]
        `scoring.aggregate_rows` output per model, for one backend.
    metric : str
        Rate metric that defines accuracy.
    gap_points : float
        Largest allowed shortfall from the best accuracy, in percentage points.

    Returns
    -------
    selection : dict | None
        The chosen model with the evidence for the choice, or None when no model has the
        metric. Cost is the measured mean cost per incident; ties go to the higher accuracy,
        then to the model name.
    """
    accuracy_dict = {
        model: 100 * aggregate[metric]["value"]
        for model, aggregate in per_model_dict.items()
        if aggregate.get(metric, {}).get("value") is not None
    }
    if not accuracy_dict:
        return None
    best_accuracy = max(accuracy_dict.values())
    eligible_list = sorted(
        model
        for model, accuracy in accuracy_dict.items()
        if accuracy >= best_accuracy - gap_points - ACCURACY_TOLERANCE
    )
    cost_dict = {
        model: per_model_dict[model].get("cost_usd_per_incident_mean") for model in eligible_list
    }

    def preference(model: str) -> tuple:
        cost = cost_dict[model]
        return (float("inf") if cost is None else cost, -accuracy_dict[model], model)

    chosen = min(eligible_list, key=preference)
    return {
        "model": chosen,
        "metric": metric,
        "best_model": max(accuracy_dict, key=lambda model: (accuracy_dict[model], model)),
        "best_accuracy_points": round(best_accuracy, 2),
        "chosen_accuracy_points": round(accuracy_dict[chosen], 2),
        "max_gap_points": gap_points,
        "eligible_models": eligible_list,
        "cost_usd_per_incident_mean": cost_dict,
        "rule": "cheapest eligible model by measured mean cost per incident",
    }


# ============= Scoring =============


def score_models_on_recording(
    recording: Any,
    models_list: list[str],
    run_fn: Callable[[str], Any],
    allowlist_set: frozenset[str],
) -> list[dict]:
    """
    Run each model on one recording and score its prediction.

    Parameters
    ----------
    recording : Any
        Recording; only `entry` (the manifest entry) is read.
    models_list : list[str]
        Models to compare.
    run_fn : Callable[[str], Any]
        Runs the evidence-first graph for one model and returns an object with `state` and
        `llm_stats`.
    allowlist_set : frozenset[str]
        Global action allowlist.

    Returns
    -------
    rows_list : list[dict]
        One scored row per model, labeled with the model and the backend.
    """
    rows_list: list[dict] = []
    for model in models_list:
        run = run_fn(model)
        prediction = graph_prediction(
            run.state, run.llm_stats, float(run.llm_stats.get("provider_seconds") or 0.0)
        )
        row = score_incident(prediction, recording.entry, allowlist_set)
        row.update({"model": model, "backend": recording.entry.backend})
        rows_list.append(row)
    return rows_list


def summarize_backend(rows_list: list[dict], models_list: list[str]) -> dict:
    """
    Aggregate one backend's rows per model and per fault.

    Parameters
    ----------
    rows_list : list[dict]
        Scored rows of one backend.
    models_list : list[str]
        Models in report order.

    Returns
    -------
    summary_dict : dict
        `incidents`, `per_model` and `per_fault` keyed by model.
    """
    per_model_rows = {
        model: [row for row in rows_list if row["model"] == model] for model in models_list
    }
    return {
        "incidents": len({row["incident_id"] for row in rows_list}),
        "per_model": {model: aggregate_rows(rows) for model, rows in per_model_rows.items()},
        "per_fault": {model: aggregate_by_fault(rows) for model, rows in per_model_rows.items()},
    }


def safe_label(model: str) -> str:
    """One-line helper turning a model id into a file-name-safe label."""
    return re.sub(r"[^A-Za-z0-9]+", "-", model).strip("-")


def replay_runner_for(
    recording: Any, prometheus_url: str, retriever: Any, settings: Any, profile: str
) -> Callable[[str], Any]:
    """
    Bind everything a replayed run needs except the model.

    Parameters
    ----------
    recording : Any
        Recording to replay.
    prometheus_url : str
        Replay Prometheus serving the recording.
    retriever : Any
        Hybrid retriever.
    settings : Any
        Settings used to build a fresh client per run.
    profile : str
        Deployment profile of the backend.

    Returns
    -------
    run_fn : Callable[[str], Any]
        Function taking a model id and returning the replayed run.
    """

    def run_fn(model: str) -> Any:
        return run_evidence_first(
            recording,
            prometheus_url,
            retriever,
            new_client(settings),
            model,
            run_label=f"bench-{safe_label(model)}",
            profile=profile,
        )

    return run_fn


# ============= Entry point =============


def run_benchmark(config_path: str = "eval/e1.yaml") -> Path:
    """
    Run every compared model on every recording of each configured backend.

    Parameters
    ----------
    config_path : str
        Benchmark config naming the split, the backends and the selection backend.

    Returns
    -------
    results_path : Path
        Path of `results/e1_incident_benchmark.json`.
    """
    config_dict = load_config(config_path)
    models_dict = models_config()
    models_list = list(models_dict["comparison_models"])
    settings = get_settings()
    allowlist_set = frozenset(load_config("allowlists.yaml")["actions"])
    recordings_dir = REPO_ROOT / load_config("replay.yaml")["recordings_dir"]
    retriever = build_retriever(settings)
    topology = load_topology()

    backends_dict: dict[str, dict] = {}
    skipped_dict: dict[str, str] = {}
    rows_list: list[dict] = []
    for backend in config_dict["backends"]:
        recordings_list = list_recordings(
            recordings_dir, split=config_dict["split"], backend=backend
        )
        if not recordings_list:
            skipped_dict[backend] = "no recordings for the configured split"
            continue
        backend_rows: list[dict] = []
        for recording in recordings_list:
            with replay_prometheus(recording) as prometheus_url:
                run_fn = replay_runner_for(
                    recording, prometheus_url, retriever, settings, config_dict["profiles"][backend]
                )
                backend_rows.extend(
                    score_models_on_recording(recording, models_list, run_fn, allowlist_set)
                )
            logger.info("benchmarked %s", recording.entry.incident_id)
        backends_dict[backend] = summarize_backend(backend_rows, models_list)
        backends_dict[backend]["grouping"] = aggregate_grouping(
            [
                score_grouping(recording.entry, recording.webhooks_list, topology)
                for recording in recordings_list
            ]
        )
        rows_list.extend(backend_rows)

    if not backends_dict:
        raise SystemExit("no recordings for any configured backend; record incidents first")

    selection_backend = config_dict["selection_backend"]
    selection = None
    if selection_backend in backends_dict:
        selection = select_default_model(
            backends_dict[selection_backend]["per_model"],
            models_dict["default_selection"]["metric"],
            models_dict["default_selection"]["max_accuracy_gap_points"],
        )
    return write_results(
        "e1_incident_benchmark",
        {
            "split": config_dict["split"],
            "models": models_list,
            "backends": backends_dict,
            "skipped_backends": skipped_dict,
            "default_model_selection": {"backend": selection_backend, **(selection or {})},
        },
        config_path,
        notes=LATENCY_NOTE,
        extra={"incidents": rows_list},
    )
