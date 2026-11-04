"""Live baseline on the Pushgateway profile: drives each planned scenario through
Pushgateway, Prometheus, Alertmanager and the running API with the original graph, then
scores the diagnoses. Writes results/e1_baseline.json."""

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.config import load_config
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.models import models_config
from incidentpilot.common.results import write_results
from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.eval.judge import assert_independent_judge
from incidentpilot.eval.legacy_scoring import legacy_prediction, pushgateway_manifest_entry
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.eval.plan import build_pushgateway_plan
from incidentpilot.eval.pushgateway_profile import clear_scenarios, run_scenario
from incidentpilot.eval.scoring import aggregate_by_fault, aggregate_rows, score_incident

logger = logging.getLogger(__name__)

# ============= Constants =============

POLL_SECONDS = 5.0
TERMINAL_STATUSES = frozenset({"diagnosed", "failed"})


# ============= Live helpers =============


def firing_alerts(prometheus_url: str) -> list[str]:
    """One-line helper listing alert names currently firing in Prometheus."""
    response = httpx.get(
        f"{prometheus_url}/api/v1/query", params={"query": 'ALERTS{alertstate="firing"}'}
    )
    response.raise_for_status()
    return [item["metric"]["alertname"] for item in response.json()["data"]["result"]]


def wait_until_quiet(prometheus_url: str, timeout_seconds: float) -> bool:
    """
    Wait until no alert is firing.

    Parameters
    ----------
    prometheus_url : str
        Prometheus base URL.
    timeout_seconds : float
        Maximum wait.

    Returns
    -------
    is_quiet : bool
        True when quiet before the timeout.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not firing_alerts(prometheus_url):
            return True
        time.sleep(POLL_SECONDS)
    return False


def wait_for_incident(
    api_url: str, since_iso: str, alert_name: str, timeout_seconds: float
) -> dict | None:
    """
    Poll the API for a finished incident of the given alert created after `since_iso`.

    Parameters
    ----------
    api_url : str
        IncidentPilot API base URL.
    since_iso : str
        Lower bound on the incident's first alert time.
    alert_name : str
        Expected alert name.
    timeout_seconds : float
        Maximum wait.

    Returns
    -------
    incident : dict | None
        Incident record, or None on timeout.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = httpx.get(f"{api_url}/incidents", params={"since": since_iso})
        response.raise_for_status()
        for incident in response.json():
            if incident["alert_name"] == alert_name and incident["status"] in TERMINAL_STATUSES:
                return incident
        time.sleep(POLL_SECONDS)
    return None


# ============= Runner =============


def run_baseline(config_path: str = "eval/e1_baseline.yaml") -> Path:
    """
    Run every planned Pushgateway incident live and write `results/e1_baseline.json`.

    Parameters
    ----------
    config_path : str
        Baseline config.

    Returns
    -------
    results_path : Path
        Path of the results file.
    """
    config_dict = load_config(config_path)
    settings = get_settings()
    scenarios_dict = load_config("eval/pushgateway_scenarios.yaml")["scenarios"]
    categories_list = load_fault_catalog()["root_cause_categories"]
    actions_list = load_config("allowlists.yaml")["actions"]
    allowlist_set = frozenset(actions_list)
    judge_model = models_config()["judge_model"]
    assert_independent_judge(judge_model, [settings.groq_model])
    judge_client = LLMClient(
        secret_value(settings.groq_api_key),
        DiskCache(settings.llm_cache_dir),
        o_offline=settings.o_llm_offline,
    )
    planned_list = [
        planned
        for planned in build_pushgateway_plan(load_config(config_dict["plan"]))
        if planned["split"] in config_dict["splits"]
    ]

    rows_list: list[dict] = []
    missing_list: list[str] = []
    for planned in planned_list:
        entry = pushgateway_manifest_entry(planned, scenarios_dict)
        clear_scenarios(config_dict["pushgateway_url"])
        if not wait_until_quiet(settings.prometheus_url, config_dict["quiet_timeout_seconds"]):
            logger.warning("alerts still firing before %s, continuing", entry.incident_id)

        since_iso = datetime.now(UTC).isoformat()
        run_scenario(
            planned["scenario"],
            config_dict["pushgateway_url"],
            config_dict["log_dir"],
            planned["params"]["value_multiplier"],
        )
        incident = wait_for_incident(
            config_dict["api_url"],
            since_iso,
            entry.expected_alerts[0],
            config_dict["incident_timeout_seconds"],
        )
        if incident is None:
            missing_list.append(entry.incident_id)
            logger.warning("no diagnosis for %s within the timeout", entry.incident_id)
            continue

        metrics_dict = incident.get("metrics_json") or {}
        prediction = legacy_prediction(
            incident.get("diagnosis") or "",
            incident.get("tool_calls_log") or [],
            metrics_dict.get("llm_stats") or {},
            int(metrics_dict.get("malformed_count") or 0),
            judge_client,
            judge_model,
            categories_list,
            actions_list,
            incident.get("first_alert_at"),
            incident.get("diagnosed_at"),
        )
        row = score_incident(prediction, entry, allowlist_set)
        row.update({"split": entry.split, "agent_incident_id": incident["id"]})
        rows_list.append(row)
        print(f"{entry.incident_id}: {json.dumps({k: row[k] for k in list(row)[:6]})}")

    clear_scenarios(config_dict["pushgateway_url"])
    metrics: dict[str, Any] = {
        split: {
            "overall": aggregate_rows([row for row in rows_list if row["split"] == split]),
            "per_scenario": aggregate_by_fault([row for row in rows_list if row["split"] == split]),
        }
        for split in config_dict["splits"]
    }
    metrics["planned_incidents"] = len(planned_list)
    metrics["missing_diagnoses"] = missing_list
    return write_results(
        "e1_baseline",
        metrics,
        config_path,
        notes="Original graph on the Pushgateway profile, run live. Root cause and action "
        "come from the judge mapping of the free-text diagnosis; grounding is the lexical "
        "heuristic in eval/scoring.legacy_claim_grounded.",
        extra={"incidents": rows_list},
    )
