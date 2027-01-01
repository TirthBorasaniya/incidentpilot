"""Construction of the live harness and recorder from configs/eval/live.yaml."""

import json
import os
from pathlib import Path

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.live import LiveConfig, LiveHarness
from incidentpilot.replay.recorder import IncidentRecorder
from incidentpilot.tools.validation import LOG_SERVICES_PER_PROFILE


def build_recorder(prometheus_container: str, recordings_dir: Path) -> IncidentRecorder:
    """
    Build the recorder of the sandbox, reading the admin token from the environment.

    Parameters
    ----------
    prometheus_container : str
        Name of the Prometheus container.
    recordings_dir : Path
        Root of the recordings.

    Returns
    -------
    recorder : IncidentRecorder
        Ready recorder.
    """
    live_dict = load_config("eval/live.yaml")
    return IncidentRecorder(
        prometheus_url=live_dict["prometheus_url"],
        prometheus_container=prometheus_container,
        api_url=live_dict["api_url"],
        admin_token=os.environ.get("ADMIN_TOKEN", ""),
        sandbox_log_dir=REPO_ROOT / live_dict["sandbox_log_dir"],
        recordings_dir=recordings_dir,
        log_services_list=sorted(LOG_SERVICES_PER_PROFILE["sandbox"]),
        log_lookback_minutes=load_config("replay.yaml")["log_lookback_minutes"],
    )


def build_harness() -> LiveHarness:
    """
    Build the live harness, reading tokens from the environment.

    Returns
    -------
    harness : LiveHarness
        Ready harness.
    """
    live_dict = load_config("eval/live.yaml")
    settings = get_settings()
    approver_list = sorted(settings.approver_id_set())
    return LiveHarness(
        LiveConfig(
            api_url=live_dict["api_url"],
            injector_url=live_dict["injector_url"],
            injector_token=os.environ.get("INJECTOR_TOKEN", ""),
            admin_token=os.environ.get("ADMIN_TOKEN", ""),
            prometheus_url=live_dict["prometheus_url"],
            approver_user_id=approver_list[0] if approver_list else "",
            manifest_path=str(REPO_ROOT / live_dict["manifest_path"]),
            quiet_timeout_seconds=live_dict["quiet_timeout_seconds"],
            observation_seconds=live_dict["observation_seconds"],
            diagnosis_timeout_seconds=live_dict["diagnosis_timeout_seconds"],
            close_timeout_seconds=live_dict["close_timeout_seconds"],
        )
    )


def planned_incidents(backend: str, split: str | None) -> list[dict]:
    """
    Read planned incidents for a backend and optional split from the committed plan.

    Parameters
    ----------
    backend : str
        `compose` or `pushgateway`.
    split : str | None
        `dev`, `heldout`, or None for both.

    Returns
    -------
    planned_list : list[dict]
        Plan items in plan order.
    """
    plan_document = json.loads(Path(REPO_ROOT / "configs/eval/incident_plan.json").read_text())
    return [
        item
        for item in plan_document["incidents"]
        if item["backend"] == backend and (split is None or item["split"] == split)
    ]
