"""End-to-end demonstration: inject one fault into the live sandbox, wait for the agent's
diagnosis and approval card, let a human approve it in Slack (or approve it through the admin
endpoint), then show the recovery and where the postmortem was written."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from incidentpilot.common import status
from incidentpilot.eval.manifest import load_fault_catalog

# ============= Constants =============

DEMO_SPLIT = "demo"
DEMO_SEED = 0
CLOSE_POLL_NOTE = "waiting for the approval, then the recovery check"


def midpoint_params(magnitude_dict: dict) -> dict:
    """
    Choose a mid-range magnitude for a catalog fault.

    Parameters
    ----------
    magnitude_dict : dict
        The `magnitude` entry of a fault: a `param`, a `kind` and its range or choices.

    Returns
    -------
    params_dict : dict
        The fault parameter set to the first choice, or the middle of the range.
    """
    if magnitude_dict["kind"] == "choice":
        return {magnitude_dict["param"]: magnitude_dict["choices"][0]}
    value = (magnitude_dict["min"] + magnitude_dict["max"]) / 2
    return {magnitude_dict["param"]: int(value) if magnitude_dict["kind"] == "int_range" else value}


def demo_plan(fault_id: str) -> dict:
    """
    Build the plan item for a demo incident.

    Parameters
    ----------
    fault_id : str
        Catalog fault, for example `F3`.

    Returns
    -------
    planned_dict : dict
        Plan item with a mid-range magnitude and no distractor.

    Raises
    ------
    ValueError
        If the fault is not in the catalog.
    """
    faults_dict = load_fault_catalog()["faults"]
    if fault_id not in faults_dict:
        raise ValueError(f"unknown fault {fault_id!r}; choose one of {sorted(faults_dict)}")
    return {
        "incident_id": f"demo-{fault_id}-{datetime.now(UTC).strftime('%H%M%S')}",
        "fault_id": fault_id,
        "split": DEMO_SPLIT,
        "seed": DEMO_SEED,
        "params": midpoint_params(faults_dict[fault_id]["magnitude"]),
        "distractor": None,
    }


def summarize_incident(incident: dict) -> list[str]:
    """
    Describe a closed agent incident in a few lines.

    Parameters
    ----------
    incident : dict
        Incident record from the agent API.

    Returns
    -------
    lines_list : list[str]
        Status, diagnosis, proposal and postmortem location.
    """
    state = incident.get("state_json") or {}
    diagnosis = state.get("diagnosis") or {}
    proposal = state.get("proposal") or {}
    lines_list = [f"incident {incident['id']}: {incident['status']}"]
    if diagnosis:
        lines_list.append(
            f"  diagnosis: {diagnosis.get('root_cause_category')} "
            f"({diagnosis.get('confidence')}): {diagnosis.get('summary')}"
        )
    if proposal:
        lines_list.append(f"  proposal: {proposal.get('action')} {proposal.get('params') or {}}")
    if state.get("postmortem_path"):
        lines_list.append(f"  postmortem: {state['postmortem_path']}")
    return lines_list


def run_demo(
    harness: Any,
    fault_id: str,
    o_auto_approve: bool,
    emit: Callable[[str], None] = print,
) -> dict:
    """
    Run one fault through the full pipeline against the live sandbox.

    Parameters
    ----------
    harness : LiveHarness
        Live harness with the endpoints and tokens of the running stack.
    fault_id : str
        Catalog fault to inject.
    o_auto_approve : bool
        Approve pending proposals through the admin endpoint; otherwise a human approves in
        Slack and the demo waits for it.
    emit : Callable[[str], None]
        Output function for progress lines.

    Returns
    -------
    result_dict : dict
        `incident_id`, `agent_incidents` (closed records) and `decisions`.
    """
    planned = demo_plan(fault_id)
    emit(f"restoring a healthy baseline before {fault_id}")
    harness.clear()
    harness.wait_until_quiet()

    injected_at = datetime.now(UTC).isoformat()
    harness.http.post(
        f"{harness.config.injector_url}/inject",
        json={
            key: planned[key]
            for key in ("incident_id", "fault_id", "split", "seed", "params", "distractor")
        },
        headers={"X-Injector-Token": harness.config.injector_token},
    ).raise_for_status()
    emit(f"injected {fault_id} {planned['params']}; waiting for the alert and the diagnosis")

    settled_list = harness.wait_for_settled(injected_at)
    decisions_dict: dict[str, dict] = {}
    for incident in settled_list:
        if incident["status"] != status.AWAITING_APPROVAL:
            emit(f"incident {incident['id']} needs no approval: {incident['status']}")
            continue
        if o_auto_approve:
            decisions_dict[incident["id"]] = harness.decide(incident["id"], "approve")
            emit(f"approved {incident['id']} through the admin endpoint")
        else:
            emit(f"incident {incident['id']} is waiting: approve it in Slack ({CLOSE_POLL_NOTE})")

    agent_ids_list = [incident["id"] for incident in settled_list]
    closed_list = harness.wait_for_closed(agent_ids_list, injected_at)
    harness.clear()
    for incident in closed_list:
        for line in summarize_incident(incident):
            emit(line)
    return {
        "incident_id": planned["incident_id"],
        "agent_incidents": closed_list,
        "decisions": decisions_dict,
    }
