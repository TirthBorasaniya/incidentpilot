"""E2: for held-out incidents with an executable expected action, inject live, approve the
agent's proposal through the shared resume path, and measure recovery."""

import logging
from datetime import datetime
from pathlib import Path

from incidentpilot.common.config import load_config
from incidentpilot.common.results import write_results
from incidentpilot.eval.live_setup import build_harness, planned_incidents
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.eval.scoring import actions_match, percentile, rate

logger = logging.getLogger(__name__)


def seconds_between(start_iso: str | None, end_iso: str | None) -> float | None:
    """One-line helper returning seconds between two ISO times, None if either is missing."""
    if not start_iso or not end_iso:
        return None
    return (datetime.fromisoformat(end_iso) - datetime.fromisoformat(start_iso)).total_seconds()


def recovery_row(outcome: dict, expected_action: dict, window_seconds: float) -> dict:
    """
    Score one live incident from its closed agent incidents.

    Parameters
    ----------
    outcome : dict
        Output of `LiveHarness.run_incident` with `o_approve=True`.
    expected_action : dict
        Expected `{action, params}`.
    window_seconds : float
        Recovery window.

    Returns
    -------
    row : dict
        `{incident_id, fault_id, executed_action, wrong_action, recovered_in_window,
        approval_to_recovery_seconds}`.
    """
    executed_list = []
    for incident in outcome["agent_incidents"]:
        state = incident.get("state_json") or {}
        execution = state.get("execution") or {}
        if (
            execution.get("ok")
            and not execution.get("dry_run")
            and execution.get("action") != "escalate"
        ):
            executed_list.append((state, execution))
    if not executed_list:
        return {
            "incident_id": outcome["incident_id"],
            "fault_id": outcome["manifest"]["fault_id"],
            "executed_action": None,
            "wrong_action": False,
            "recovered_in_window": False,
            "approval_to_recovery_seconds": None,
        }
    state, execution = executed_list[0]
    verification = state.get("verification") or {}
    approval_ts = (state.get("approval") or {}).get("ts")
    elapsed = seconds_between(approval_ts, verification.get("recovered_at"))
    return {
        "incident_id": outcome["incident_id"],
        "fault_id": outcome["manifest"]["fault_id"],
        "executed_action": {"action": execution["action"], "params": execution.get("params")},
        "wrong_action": not actions_match(execution, expected_action),
        "recovered_in_window": bool(verification.get("recovered"))
        and elapsed is not None
        and elapsed <= window_seconds,
        "approval_to_recovery_seconds": elapsed,
    }


def run_recovery(config_path: str = "eval/e2.yaml") -> Path:
    """
    Run E2 live and write `results/e2_recovery.json`.

    Parameters
    ----------
    config_path : str
        E2 config.

    Returns
    -------
    results_path : Path
        Results file path.
    """
    config_dict = load_config(config_path)
    catalog_dict = load_fault_catalog()["faults"]
    profile = "kubernetes" if config_dict["backend"] == "kubernetes" else "sandbox"
    # E1 recordings of the same held-out ids must stay rejection-only, so E2 does not record
    harness = build_harness(o_record=False, profile=profile)
    planned_list = [
        planned
        for planned in planned_incidents(config_dict["backend"], config_dict["split"])
        if not config_dict["executable_only"]
        or catalog_dict[planned["fault_id"]]["action"]["action"] != "escalate"
    ]

    rows_list = []
    for planned in planned_list:
        outcome = harness.run_incident(planned, o_approve=True)
        row = recovery_row(
            outcome,
            catalog_dict[planned["fault_id"]]["action"],
            config_dict["recovery_window_seconds"],
        )
        rows_list.append(row)
        logger.info("recovery %s: %s", planned["incident_id"], row)

    executed_list = [row for row in rows_list if row["executed_action"] is not None]
    times_list = [
        row["approval_to_recovery_seconds"]
        for row in rows_list
        if row["recovered_in_window"] and row["approval_to_recovery_seconds"] is not None
    ]
    metrics = {
        "backend": config_dict["backend"],
        "split": config_dict["split"],
        "incidents": len(rows_list),
        "recovery_rate_within_window": rate(
            sum(1 for row in rows_list if row["recovered_in_window"]), len(rows_list)
        ),
        "executed_incidents": len(executed_list),
        "wrong_action_rate": rate(
            sum(1 for row in executed_list if row["wrong_action"]), len(executed_list)
        ),
        "approval_to_recovery_seconds": {
            "p50": percentile(times_list, 50),
            "p95": percentile(times_list, 95),
            "n": len(times_list),
        },
        "per_fault": {
            fault_id: rate(
                sum(
                    1
                    for row in rows_list
                    if row["fault_id"] == fault_id and row["recovered_in_window"]
                ),
                sum(1 for row in rows_list if row["fault_id"] == fault_id),
            )
            for fault_id in sorted({row["fault_id"] for row in rows_list})
        },
    }
    name = (
        "e2_recovery"
        if config_dict["backend"] == "compose"
        else f"e2_recovery_{config_dict['backend']}"
    )
    return write_results(
        name,
        metrics,
        config_path,
        notes="Live runs; every pending proposal was approved through the admin endpoint, "
        "which calls the Slack handler's resume path. Recovery is the verification query "
        "clearing for two consecutive 15 s polls within the window.",
        extra={"incidents": rows_list},
    )
