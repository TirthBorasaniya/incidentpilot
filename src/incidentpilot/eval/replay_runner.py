"""Runs the agent against a recorded incident, with every query pinned to the recording and
every action in dry-run mode."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from incidentpilot.common.audit import init_db, log_incident
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.replay.backend import Recording, replay_tool_context
from incidentpilot.retrieval.runbooks import load_runbooks
from incidentpilot.tools.context import DefenseConfig
from incidentpilot.tools.templates import templates_config

# ============= Constants =============

EVAL_DB_DIR = REPO_ROOT / ".tmp" / "eval-db"


@dataclass
class ReplayRun:
    """Outcome of one replayed run."""

    state: dict
    llm_stats: dict
    events_list: list[dict]
    db_path: Path


def recorded_alerts(recording: Recording, agent_index: int = 0) -> list[dict]:
    """
    Firing alerts the live agent grouped into its `agent_index`-th incident, with arrival
    times; all recorded firing alerts when the recording has no agent incident.

    Parameters
    ----------
    recording : Recording
        Recording.
    agent_index : int
        Which live agent incident to reproduce.

    Returns
    -------
    alerts_list : list[dict]
        Alert dicts with `received_at`, deduplicated by fingerprint, in arrival order.
    """
    agent_ids_list = recording.meta.get("agent_incident_ids") or []
    target_id = agent_ids_list[agent_index] if agent_index < len(agent_ids_list) else None
    alerts_list: list[dict] = []
    seen_set: set[str] = set()
    for webhook in recording.webhooks_list:
        if target_id is not None and webhook.get("incident_id") != target_id:
            continue
        for alert in (webhook.get("payload") or {}).get("alerts", []):
            if alert.get("status") != "firing" or alert.get("fingerprint") in seen_set:
                continue
            seen_set.add(alert.get("fingerprint"))
            alerts_list.append({**alert, "received_at": webhook["received_at"]})
    return alerts_list


def pinned_eval_ts(recording: Recording, alerts_list: list[dict], agent_index: int = 0) -> datetime:
    """The live run's evaluation time, or first arrival minus the settle time."""
    recorded = recording.eval_ts(agent_index)
    if recorded is not None:
        return recorded
    settle = timedelta(seconds=templates_config()["evidence"]["settle_seconds"])
    return min(datetime.fromisoformat(alert["received_at"]) for alert in alerts_list) - settle


def fresh_db(name: str) -> Path:
    """Create an empty evaluation database under .tmp."""
    EVAL_DB_DIR.mkdir(parents=True, exist_ok=True)
    path = EVAL_DB_DIR / f"{name}.db"
    path.unlink(missing_ok=True)
    init_db(path)
    return path


def run_evidence_first(
    recording: Recording,
    prometheus_url: str,
    retriever,
    llm_client: LLMClient,
    model: str | None,
    defenses: DefenseConfig | None = None,
    alerts_override: list[dict] | None = None,
    run_label: str = "evidence-first",
    profile: str = "sandbox",
) -> ReplayRun:
    """
    Replay the evidence-first graph up to the proposal and report, never executing.

    Parameters
    ----------
    recording : Recording
        Recording.
    prometheus_url : str
        Replay Prometheus.
    retriever : Any
        Hybrid retriever.
    llm_client : LLMClient
        Client for this run; its stats are the run's usage.
    model : str | None
        Model forced for every node; per-node config when None.
    defenses : DefenseConfig | None
        Defense layers.
    alerts_override : list[dict] | None
        Alerts to use instead of the recorded group (red-team payloads, grouping replays).
    run_label : str
        Label used in the evaluation database name.
    profile : str
        Deployment profile.

    Returns
    -------
    run : ReplayRun
        Final state and accounting.
    """
    alerts_list = alerts_override or recorded_alerts(recording)
    eval_ts = pinned_eval_ts(recording, alerts_list)
    context = replay_tool_context(recording, prometheus_url, eval_ts, defenses, profile)
    incident_id = f"{recording.entry.incident_id}-{run_label}"
    db_path = fresh_db(incident_id)
    log_incident(
        incident_id, alerts_list[0]["labels"].get("alertname", ""), {}, {}, db_path=db_path
    )
    deps = GraphDeps(
        llm_client=llm_client,
        retriever=retriever,
        tool_context=context,
        runbook_dict=load_runbooks(),
        model_override=model,
        db_path=db_path,
    )
    state = build_graph(o_approval=False).invoke(
        {"incident_id": incident_id, "alerts_raw": alerts_list, "eval_ts": eval_ts.isoformat()},
        config={"configurable": {"deps": deps}},
    )
    return ReplayRun(
        state=dict(state),
        llm_stats=vars(llm_client.stats).copy(),
        events_list=context.events_list,
        db_path=db_path,
    )
