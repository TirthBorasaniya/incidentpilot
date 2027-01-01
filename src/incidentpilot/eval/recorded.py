"""What recorded incidents say: how often the diagnosis matched the injected fault, and a run file
of each one for the run inspector."""

import json
from datetime import datetime
from pathlib import Path

from incidentpilot.common.config import load_config
from incidentpilot.common.results import write_results
from incidentpilot.eval.manifest import FaultManifestEntry, load_fault_catalog
from incidentpilot.eval.predictions import graph_prediction
from incidentpilot.eval.recording import FAILED_DIR_NAME
from incidentpilot.eval.scoring import rate, score_incident
from incidentpilot.replay.backend import Recording, load_recording

# ============= Constants =============

RESULTS_NAME = "recorded_incidents"
RUN_FILE_NAME = "run.json"
RESULTS_NOTES = (
    "Live incidents of the development split, one after another in the sandbox. A diagnosis "
    "matches when its root cause category is that of the injected fault. alert_name_alone_matches "
    "is what a table from the name of the root alert to one cause reaches on the same incidents, "
    "without evidence or a model. Every proposal was rejected, so nothing was changed. A failed "
    "attempt ended with a service, a limit or an alert that never came, and was repeated."
)


# ============= Scores =============


def alert_name_table() -> dict[str, str]:
    """One-line helper mapping each root alert to the cause of the first catalog fault with it."""
    table_dict: dict[str, str] = {}
    for fault_dict in load_fault_catalog()["faults"].values():
        table_dict.setdefault(fault_dict["root_alert"], fault_dict["root_cause_category"])
    return table_dict


def model_calls(recording: Recording) -> list[dict]:
    """One-line helper returning the model calls of the fault's own incident."""
    calls_dict = json.loads((recording.path / "model_calls.json").read_text())
    return calls_dict.get(recording.agent_incidents_list[0]["id"], [])


def recorded_row(recording: Recording) -> dict:
    """
    Compare one recorded incident with its injected fault.

    Parameters
    ----------
    recording : Recording
        Recording whose first agent incident is that of the fault.

    Returns
    -------
    row_dict : dict
        What was injected, what the agent concluded, whether they match, and what it used.
    """
    entry = recording.entry
    state = recording.agent_incidents_list[0].get("state_json") or {}
    diagnosis = state.get("diagnosis") or {}
    score_dict = score_incident(
        graph_prediction(state, {}, None),
        entry,
        frozenset(load_config("allowlists.yaml")["actions"]),
    )
    calls_list = model_calls(recording)
    usage_list = [call.get("usage") or {} for call in calls_list]
    failed_paths = (recording.path.parent / FAILED_DIR_NAME).glob(f"{entry.incident_id}-*.json")
    return {
        "incident_id": entry.incident_id,
        "fault_id": entry.fault_id,
        "fault": recording.meta["fault_name"],
        "injected": entry.expected_root_cause_category,
        "diagnosed": diagnosis.get("root_cause_category"),
        "matches": score_dict["root_cause_correct"],
        "confidence": diagnosis.get("confidence"),
        "written_by_model": bool(diagnosis) and not diagnosis.get("fallback"),
        "alert_name_alone_matches": alert_name_table()[entry.expected_root_alert]
        == entry.expected_root_cause_category,
        "expected_action": entry.expected_action.model_dump(),
        "proposed_action": (state.get("proposal") or {}).get("action"),
        "action_matches": score_dict["action_correct"],
        "model": recording.meta["model"],
        "model_requests": len(calls_list),
        "tokens": sum(int(usage.get("total_tokens") or 0) for usage in usage_list),
        "failed_attempts": len(list(failed_paths)),
        "recorded_at": recording.meta["window_end"],
        "git_sha": recording.meta["git_sha"],
    }


def write_recorded_results(
    recordings_list: list[Recording], planned_count: int, results_dir: Path
) -> Path:
    """
    Write how often the diagnosis matched the injected fault.

    Parameters
    ----------
    recordings_list : list[Recording]
        Recorded incidents in the order of the plan.
    planned_count : int
        Incidents that were meant to be recorded.
    results_dir : Path
        Folder of the results file.

    Returns
    -------
    path : Path
        The written file.
    """
    rows_list = [recorded_row(recording) for recording in recordings_list]
    count = len(rows_list)
    metrics = {
        "incidents_planned": planned_count,
        "incidents_recorded": count,
        "models": sorted({row["model"] for row in rows_list}),
        "diagnosis_matches_fault": rate(sum(row["matches"] for row in rows_list), count),
        "alert_name_alone_matches": rate(
            sum(row["alert_name_alone_matches"] for row in rows_list), count
        ),
        "action_matches": rate(sum(row["action_matches"] for row in rows_list), count),
        "diagnoses_written_by_model": sum(row["written_by_model"] for row in rows_list),
        "model_requests": sum(row["model_requests"] for row in rows_list),
        "tokens": sum(row["tokens"] for row in rows_list),
        "failed_attempts": sum(row["failed_attempts"] for row in rows_list),
        "commits": sorted({row["git_sha"] for row in rows_list}),
    }
    return write_results(
        RESULTS_NAME,
        metrics,
        "eval/recording.yaml",
        notes=RESULTS_NOTES,
        results_dir=results_dir,
        extra={"incidents": rows_list},
    )


# ============= Run files for the inspector =============


def run_outcome(row_dict: dict, entry: FaultManifestEntry) -> str:
    """
    Say in two sentences how the run ended.

    Parameters
    ----------
    row_dict : dict
        Output of `recorded_row`.
    entry : FaultManifestEntry
        Ground truth of the fault.

    Returns
    -------
    text : str
        Whether the diagnosis matches the injected fault, and what was proposed.
    """
    injected = entry.expected_root_cause_category
    if row_dict["diagnosed"] is None:
        text = f"No diagnosis. The injected fault is {injected}."
    elif row_dict["matches"]:
        text = f"The diagnosis matches the injected fault, {injected}."
    else:
        text = f"The diagnosis says {row_dict['diagnosed']}, but the injected fault is {injected}."
    if row_dict["diagnosed"] and not row_dict["written_by_model"]:
        text += " The program wrote it, because the model's replies were not valid."
    if row_dict["proposed_action"]:
        text += f" The agent proposed {row_dict['proposed_action']}."
    return f"{text} A recording rejects every proposal, so nothing was changed."


def run_file(recording: Recording) -> dict:
    """
    Build the run file of a recorded incident: everything that the inspector's page shows.

    Parameters
    ----------
    recording : Recording
        Recording whose first agent incident is that of the fault.

    Returns
    -------
    run_dict : dict
        Run file in the format `incidentpilot-incident`.
    """
    entry, meta = recording.entry, recording.meta
    row_dict = recorded_row(recording)
    magnitude = ", ".join(
        f"{name.replace('_', ' ')} {value}" for name, value in entry.params.items()
    )
    result = "match" if row_dict["matches"] else "no match"
    title = f"{meta['fault_name']}, {magnitude}: {result}"
    day = f"{datetime.fromisoformat(meta['window_end']):%d %B %Y}".lstrip("0")
    source = "a stand-in that answers without reading" if meta["rehearsal"] else meta["model"]
    return {
        "format": "incidentpilot-incident",
        "run_id": entry.incident_id,
        "title": f"Rehearsal: {title}" if meta["rehearsal"] else title,
        "origin": f"IncidentPilot, recorded on {day} at commit {meta['git_sha']} with {source}: "
        f"{row_dict['model_requests']} requests, {row_dict['tokens']:,} tokens.",
        "outcome": run_outcome(row_dict, entry),
        "notes": [
            "The raw results. The page shows the summary of each result that the model was given."
        ],
        "question_name": "alert",
        "reference_name": "runbook",
        "recording": {
            "incident": recording.agent_incidents_list[0],
            "model_calls": model_calls(recording),
        },
    }


def write_run_files(recordings_dir: Path, incident_ids: list[str]) -> list[Path]:
    """
    Write the run file of every recorded incident next to its recording.

    Parameters
    ----------
    recordings_dir : Path
        Root of the recordings.
    incident_ids : list[str]
        Incidents in the order of the page. One without a recording is left out.

    Returns
    -------
    paths_list : list[Path]
        The run files.
    """
    paths_list = []
    for incident_id in incident_ids:
        folder = recordings_dir / incident_id
        if (folder / "meta.json").is_file():
            path = folder / RUN_FILE_NAME
            path.write_text(json.dumps(run_file(load_recording(folder)), indent=1))
            paths_list.append(path)
    return paths_list
