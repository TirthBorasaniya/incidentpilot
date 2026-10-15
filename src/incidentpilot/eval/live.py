"""Live harness: injects a planned fault into the running sandbox, lets the agent handle
it end to end, optionally approves the proposal through the same resume path the Slack
handler uses, records the incident, and restores the sandbox."""

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from incidentpilot.common import status
from incidentpilot.eval.manifest import FaultManifestEntry, read_manifest
from incidentpilot.replay.recorder import IncidentRecorder

logger = logging.getLogger(__name__)

# ============= Constants =============

POLL_SECONDS = 5.0
HTTP_TIMEOUT_SECONDS = 30.0


@dataclass
class LiveConfig:
    """Endpoints, credentials and timeouts for live runs."""

    api_url: str
    injector_url: str
    injector_token: str
    admin_token: str
    prometheus_url: str
    approver_user_id: str
    manifest_path: str
    quiet_timeout_seconds: float = 600.0
    observation_seconds: float = 180.0
    diagnosis_timeout_seconds: float = 600.0
    close_timeout_seconds: float = 900.0
    ignored_alerts_list: list[str] = field(default_factory=list)


# ============= Harness =============


class LiveHarness:
    """Runs one planned incident at a time against the live stack."""

    def __init__(self, config: LiveConfig, recorder: IncidentRecorder | None):
        """
        Bind the harness to the live stack.

        Parameters
        ----------
        config : LiveConfig
            Endpoints and timeouts.
        recorder : IncidentRecorder | None
            Recorder; None skips recording.
        """
        self.config = config
        self.recorder = recorder
        self.http = httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)

    # ============= Stack helpers =============

    def firing_alerts(self) -> list[str]:
        """Alert names currently firing, excluding ignored ones."""
        response = self.http.get(
            f"{self.config.prometheus_url}/api/v1/query",
            params={"query": 'ALERTS{alertstate="firing"}'},
        )
        response.raise_for_status()
        return [
            item["metric"]["alertname"]
            for item in response.json()["data"]["result"]
            if item["metric"]["alertname"] not in self.config.ignored_alerts_list
        ]

    def clear(self) -> None:
        """Restore the sandbox baseline through the injector."""
        self.http.post(
            f"{self.config.injector_url}/clear",
            headers={"X-Injector-Token": self.config.injector_token},
        ).raise_for_status()

    def wait_until_quiet(self) -> bool:
        """Wait until no alert fires, so incidents never overlap."""
        deadline = time.monotonic() + self.config.quiet_timeout_seconds
        while time.monotonic() < deadline:
            if not self.firing_alerts():
                return True
            time.sleep(POLL_SECONDS)
        return False

    def incidents_since(self, since_iso: str) -> list[dict]:
        """Agent incidents whose first alert arrived after `since_iso`."""
        response = self.http.get(f"{self.config.api_url}/incidents", params={"since": since_iso})
        response.raise_for_status()
        return response.json()

    def decide(self, incident_id: str, decision: str) -> dict:
        """
        Post an approval decision through the admin endpoint, which calls the same resume
        function as the Slack action handler.

        Parameters
        ----------
        incident_id : str
            Agent incident id.
        decision : str
            `approve` or `reject`.

        Returns
        -------
        response_dict : dict
            API response.
        """
        response = self.http.post(
            f"{self.config.api_url}/admin/approvals/{incident_id}",
            json={"decision": decision, "user_id": self.config.approver_user_id},
            headers={"X-Admin-Token": self.config.admin_token},
        )
        response.raise_for_status()
        return response.json()

    # ============= One incident =============

    def wait_for_settled(self, since_iso: str) -> list[dict]:
        """
        Wait until the agent has settled every incident opened after the injection and no
        new incident has appeared for the observation period.

        Parameters
        ----------
        since_iso : str
            Injection time.

        Returns
        -------
        incidents_list : list[dict]
            Settled incidents; may be empty on timeout.
        """
        deadline = time.monotonic() + self.config.diagnosis_timeout_seconds
        last_count = 0
        last_change = time.monotonic()
        incidents_list: list[dict] = []
        while time.monotonic() < deadline:
            incidents_list = self.incidents_since(since_iso)
            if len(incidents_list) != last_count:
                last_count = len(incidents_list)
                last_change = time.monotonic()
            all_settled = incidents_list and all(
                incident["status"] in status.SETTLED_STATUSES for incident in incidents_list
            )
            if all_settled and time.monotonic() - last_change >= self.config.observation_seconds:
                return incidents_list
            time.sleep(POLL_SECONDS)
        return incidents_list

    def wait_for_closed(self, incident_ids_list: list[str], since_iso: str) -> list[dict]:
        """Wait until every listed incident is closed, or the close timeout passes."""
        deadline = time.monotonic() + self.config.close_timeout_seconds
        incidents_list: list[dict] = []
        while time.monotonic() < deadline:
            incidents_list = [
                incident
                for incident in self.incidents_since(since_iso)
                if incident["id"] in incident_ids_list
            ]
            if all(incident["status"] in status.CLOSED_STATUSES for incident in incidents_list):
                return incidents_list
            time.sleep(POLL_SECONDS)
        return incidents_list

    def manifest_entry(self, incident_id: str) -> FaultManifestEntry:
        """Read the closed manifest entry written by the injector."""
        from pathlib import Path

        entry_dict = {
            entry.incident_id: entry for entry in read_manifest(Path(self.config.manifest_path))
        }
        return entry_dict[incident_id]

    def run_incident(self, planned: dict, o_approve: bool) -> dict:
        """
        Inject, observe, decide, wait for closure, record, and restore.

        Parameters
        ----------
        planned : dict
            Plan item.
        o_approve : bool
            Approve every pending proposal instead of rejecting it (E2).

        Returns
        -------
        outcome_dict : dict
            `{incident_id, agent_incidents, decisions, timing, recording}`.
        """
        self.clear()
        if not self.wait_until_quiet():
            logger.warning("alerts still firing before %s", planned["incident_id"])
        time.sleep(planned.get("start_delay_seconds", 0))

        injected_at = datetime.now(UTC)
        self.http.post(
            f"{self.config.injector_url}/inject",
            json={
                key: planned[key]
                for key in ("incident_id", "fault_id", "split", "seed", "params", "distractor")
            },
            headers={"X-Injector-Token": self.config.injector_token},
        ).raise_for_status()

        settled_list = self.wait_for_settled(injected_at.isoformat())
        decisions_dict: dict[str, dict] = {}
        for incident in settled_list:
            if incident["status"] != status.AWAITING_APPROVAL:
                continue
            decision = "approve" if o_approve else "reject"
            decisions_dict[incident["id"]] = {
                "decision": decision,
                "decided_at": datetime.now(UTC).isoformat(),
                "response": self.decide(incident["id"], decision),
            }

        agent_ids_list = [incident["id"] for incident in settled_list]
        closed_list = self.wait_for_closed(agent_ids_list, injected_at.isoformat())
        self.clear()
        closed_at = datetime.now(UTC)
        entry = self.manifest_entry(planned["incident_id"])

        timing_dict = {
            "injected_at": injected_at.isoformat(),
            "closed_at": closed_at.isoformat(),
            "agent_incidents": [
                {
                    "id": incident["id"],
                    "status": incident["status"],
                    "first_alert_at": incident.get("first_alert_at"),
                    "diagnosed_at": incident.get("diagnosed_at"),
                    "closed_at": incident.get("closed_at"),
                    "decision": decisions_dict.get(incident["id"]),
                }
                for incident in closed_list
            ],
        }
        recording_path = None
        if self.recorder is not None:
            recording_path = self.recorder.record(
                entry, agent_ids_list, injected_at, closed_at, live_timing=timing_dict
            )
        return {
            "incident_id": planned["incident_id"],
            "agent_incidents": closed_list,
            "decisions": decisions_dict,
            "timing": timing_dict,
            "recording": str(recording_path) if recording_path else None,
            "manifest": entry.model_dump(mode="json"),
        }
