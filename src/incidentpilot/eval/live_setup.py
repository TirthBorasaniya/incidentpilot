"""Construction of the live harness and recorder from configs/eval/live.yaml."""

import json
import os
from pathlib import Path

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.live import LiveConfig, LiveHarness
from incidentpilot.replay.recorder import IncidentRecorder
from incidentpilot.tools.validation import LOG_SERVICES_PER_PROFILE


def build_compose_recorder(live_dict: dict, replay_dict: dict, profile: str) -> IncidentRecorder:
    """Recorder over the Docker Prometheus container and the sandbox log files."""
    import docker

    return IncidentRecorder(
        prometheus_url=live_dict["prometheus_url"],
        prometheus_container=docker.from_env().containers.get(live_dict["prometheus_container"]),
        db_path=REPO_ROOT / live_dict["agent_db_path"],
        sandbox_log_dir=REPO_ROOT / live_dict["sandbox_log_dir"],
        recordings_dir=REPO_ROOT / replay_dict["recordings_dir"],
        log_services_list=sorted(LOG_SERVICES_PER_PROFILE[profile]),
        log_lookback_minutes=replay_dict["log_lookback_minutes"],
    )


def build_kubernetes_recorder(live_dict: dict, replay_dict: dict, profile: str) -> IncidentRecorder:
    """Recorder over the Prometheus pod and the pod logs read through the Kubernetes API."""
    from functools import partial

    from kubernetes import client, config

    from incidentpilot.replay.recorder import copy_snapshot_from_pod
    from incidentpilot.tools.logs import KubernetesLogReader

    config.load_kube_config()
    core_api = client.CoreV1Api()
    k8s_dict = live_dict["kubernetes"]
    log_dir = REPO_ROOT / k8s_dict["sandbox_log_dir"]
    services_list = sorted(LOG_SERVICES_PER_PROFILE[profile])
    reader = KubernetesLogReader(core_api, load_config("executor.yaml")["kubernetes"]["namespace"])
    return IncidentRecorder(
        prometheus_url=live_dict["prometheus_url"],
        prometheus_container=None,
        db_path=REPO_ROOT / live_dict["agent_db_path"],
        sandbox_log_dir=log_dir,
        recordings_dir=REPO_ROOT / replay_dict["recordings_dir"],
        log_services_list=services_list,
        log_lookback_minutes=replay_dict["log_lookback_minutes"],
        snapshot_copier=partial(
            copy_snapshot_from_pod,
            core_api,
            k8s_dict["namespace"],
            k8s_dict["prometheus_pod"],
            k8s_dict["prometheus_container"],
        ),
        log_collector=lambda minutes: reader.dump(services_list, log_dir, minutes),
    )


def build_harness(
    o_record: bool = True, profile: str = "sandbox", backend: str = "compose"
) -> LiveHarness:
    """
    Build the live harness, reading tokens from the environment.

    Parameters
    ----------
    o_record : bool
        Attach a recorder.
    profile : str
        Profile whose log allowlist the recorder copies.
    backend : str
        `compose` records from the Docker Prometheus container and the log files; `kubernetes`
        records from the Prometheus pod and dumps pod logs through the Kubernetes API, using
        the administrator kubeconfig of the host (not the agent's service account).

    Returns
    -------
    harness : LiveHarness
        Ready harness.
    """
    live_dict = load_config("eval/live.yaml")
    replay_dict = load_config("replay.yaml")
    settings = get_settings()
    approver_list = sorted(settings.approver_id_set())
    config = LiveConfig(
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
    recorder = None
    if o_record:
        recorder = (
            build_kubernetes_recorder(live_dict, replay_dict, profile)
            if backend == "kubernetes"
            else build_compose_recorder(live_dict, replay_dict, profile)
        )
    return LiveHarness(config, recorder)


def planned_incidents(backend: str, split: str | None) -> list[dict]:
    """
    Read planned incidents for a backend and optional split from the committed plan.

    Parameters
    ----------
    backend : str
        `compose`, `kubernetes`, or `pushgateway`.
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
