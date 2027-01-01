"""Records planned incidents one after another without supervision: saves each one as it finishes,
repeats one that failed, and waits when the model's requests of a day are used up."""

import fcntl
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from incidentpilot.common import status
from incidentpilot.eval.manifest import FaultManifestEntry

# ============= Constants =============

FAILED_DIR_NAME = "failed"


def take_lock(path: Path) -> TextIO | None:
    """
    Make sure that only one recording runs, because a second one would replace its containers.

    Parameters
    ----------
    path : Path
        Lock file, created when absent.

    Returns
    -------
    lock_file : TextIO | None
        The open file, which holds the lock until it is closed or the process ends, however it
        ends; None when another process holds it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.open("a")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    return lock_file


# ============= Outcome of one incident =============


def is_recorded(recordings_dir: Path, incident_id: str) -> bool:
    """One-line helper: the recorder writes this file last, so an interrupted recording lacks it."""
    return (recordings_dir / incident_id / "meta.json").is_file()


def fault_incident(entry: FaultManifestEntry, incidents_list: list[dict]) -> dict | None:
    """
    Find the agent's incident that belongs to the injected fault. Alerts that only follow from it
    can open incidents of their own.

    Parameters
    ----------
    entry : FaultManifestEntry
        Ground truth of the fault.
    incidents_list : list[dict]
        Incidents that the agent opened after the injection.

    Returns
    -------
    incident : dict | None
        The incident with the fault's root alert, else with another alert of the fault.
    """
    for name in [entry.expected_root_alert, *entry.expected_alerts]:
        for incident in incidents_list:
            if any(alert["alertname"] == name for alert in incident.get("alerts") or []):
                return incident
    return None


def outcome_problem(outcome: dict) -> str:
    """
    Say why an outcome is no recording of the agent's work.

    Parameters
    ----------
    outcome : dict
        Output of `LiveHarness.run_incident`.

    Returns
    -------
    problem : str
        Empty when the agent closed the fault's incident, whatever it concluded.
    """
    if not outcome["o_quiet_before"]:
        return "an earlier alert was still firing when the fault was injected"
    entry = FaultManifestEntry.model_validate(outcome["manifest"])
    incident = fault_incident(entry, outcome["agent_incidents"])
    if incident is None:
        return f"no alert of the fault reached the agent ({', '.join(entry.expected_alerts)})"
    if incident["status"] == status.FAILED:
        return f"the agent stopped: {(incident.get('metrics_json') or {}).get('error')}"
    if incident["status"] not in status.CLOSED_STATUSES:
        return f"the agent did not finish, its status is still {incident['status']}"
    return ""


def limit_wait_seconds(outcome: dict) -> float | None:
    """One-line helper returning the wait that the model's provider asked for, None without one."""
    waits_list = [
        wait
        for incident in outcome.get("agent_incidents", [])
        if (wait := (incident.get("metrics_json") or {}).get("retry_after_seconds")) is not None
    ]
    return max(waits_list, default=None)


# ============= Run =============


class UnattendedRecording:
    """Works through a list of planned incidents and continues where an earlier run stopped."""

    def __init__(
        self,
        harness: Any,
        recorder: Any,
        stack: Any,
        config_dict: dict,
        details_fn: Callable[[dict], dict],
        say: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """
        Bind the run to the running stack.

        Parameters
        ----------
        harness : LiveHarness
            Injects a fault and follows the agent until it has closed the incident.
        recorder : IncidentRecorder
            Saves a closed incident.
        stack : RecordingStack
            Restarted after an incident failed.
        config_dict : dict
            Parsed `configs/eval/recording.yaml`.
        details_fn : Callable[[dict], dict]
            Returns what a recording of a planned incident stores besides, such as the commit.
        say : Callable[[str], None]
            Prints a progress line.
        sleep : Callable[[float], None]
            Waits for a number of seconds.
        """
        self.harness = harness
        self.recorder = recorder
        self.stack = stack
        self.config_dict = config_dict
        self.details_fn = details_fn
        self.say = say
        self.sleep = sleep
        self.waits_left = int(config_dict["max_limit_waits"])
        self.saved_outcome: dict = {}

    def run(self, planned_list: list[dict], after_each: Callable[[dict], None]) -> dict[str, str]:
        """
        Record every incident that has no recording yet.

        Parameters
        ----------
        planned_list : list[dict]
            Plan items in the order of the recording.
        after_each : Callable[[dict], None]
            Called with the plan item after its recording is saved.

        Returns
        -------
        problems_dict : dict[str, str]
            Incidents that could not be recorded, with the reason.
        """
        problems_dict: dict[str, str] = {}
        for planned in planned_list:
            if is_recorded(self.recorder.recordings_dir, planned["incident_id"]):
                continue
            # the saved fault may have opened a second incident that used up the day's requests
            self.wait_for_limit(self.saved_outcome)
            self.saved_outcome = {}
            problem = self.record(planned)
            if problem:
                problems_dict[planned["incident_id"]] = problem
            else:
                after_each(planned)
        return problems_dict

    def record(self, planned: dict) -> str:
        """
        Record one incident, with another attempt after a clean start when it fails.

        Parameters
        ----------
        planned : dict
            Plan item.

        Returns
        -------
        problem : str
            Why every attempt failed; empty when the incident is saved.
        """
        incident_id = planned["incident_id"]
        attempts_left = int(self.config_dict["attempts_per_incident"])
        while True:
            outcome: dict = {}
            try:
                self.say(f"{incident_id}: waiting for a quiet sandbox, then injecting the fault")
                outcome = self.harness.run_incident(planned, o_approve=False)
                problem = outcome_problem(outcome)
                if not problem:
                    self.save(planned, outcome)
                    self.saved_outcome = outcome
                    return ""
            # nobody watches: one incident that fails must not end the whole run
            except Exception as error:  # noqa: BLE001
                problem = f"{type(error).__name__}: {str(error).partition(chr(10))[0]}"
            self.say(f"{incident_id}: not recorded, {problem}")
            self.keep_failed(incident_id, outcome, problem)

            if self.wait_for_limit(outcome):
                continue
            attempts_left -= 1
            if attempts_left == 0:
                return problem
            self.say("starting the sandbox again for another attempt")
            self.stack.restart()

    def wait_for_limit(self, outcome: dict) -> bool:
        """
        Wait when the model's requests of a day were used up during an incident.

        Parameters
        ----------
        outcome : dict
            Output of `LiveHarness.run_incident`, empty when it failed.

        Returns
        -------
        o_waited : bool
            Whether there was a limit to wait for. An attempt that failed at it does not count.
        """
        wait_seconds = limit_wait_seconds(outcome)
        if wait_seconds is None or self.waits_left == 0:
            return False
        self.waits_left -= 1
        wait_seconds = max(wait_seconds, float(self.config_dict["limit_wait_seconds"]))
        until = datetime.now() + timedelta(seconds=wait_seconds)
        self.say(f"the model's limit is used up, going on at {until:%H:%M on %d %B}")
        self.sleep(wait_seconds)
        return True

    def save(self, planned: dict, outcome: dict) -> None:
        """One-line helper storing a closed incident, with the fault's own incident first."""
        entry = FaultManifestEntry.model_validate(outcome["manifest"])
        first = fault_incident(entry, outcome["agent_incidents"])
        incidents_list = sorted(outcome["agent_incidents"], key=lambda item: item is not first)
        self.recorder.record(
            entry,
            [incident["id"] for incident in incidents_list],
            datetime.fromisoformat(outcome["timing"]["injected_at"]),
            datetime.fromisoformat(outcome["timing"]["closed_at"]),
            live_timing=outcome["timing"],
            details=self.details_fn(planned),
        )

    def keep_failed(self, incident_id: str, outcome: dict, problem: str) -> None:
        """One-line helper keeping what is known about a failed attempt for a later look."""
        folder = self.recorder.recordings_dir / FAILED_DIR_NAME
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{incident_id}-{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
        path.write_text(json.dumps({"problem": problem, **outcome}, indent=2, default=str))
