"""Action executor for the Compose sandbox. It re-validates every action against the
allowlist regardless of what the LLM produced, runs the action of an incident at most once,
supports dry runs, and writes an audit row before and after each execution."""

import logging
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from incidentpilot.common.audit import (
    finish_action,
    get_action_run,
    reserve_action,
    write_audit,
)
from incidentpilot.common.config import load_config
from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.common.status import APPROVAL_TTL
from incidentpilot.tools.actions import validate_action
from incidentpilot.tools.validation import ToolInputError

logger = logging.getLogger(__name__)

# ============= Constants =============

EXECUTOR_CONFIG = load_config("executor.yaml")
DESCRIPTIONS_DICT = {
    "restart_service": "restart every container of {service}; it is unavailable for seconds",
    "scale_service": "scale {service} to {replicas} replicas; running replicas are not restarted",
    "rollback_model": "activate the previous model registry version on every model-server replica",
    "pause_retraining": "set the retraining pause flag; scheduled runs are skipped until resumed",
    "resume_retraining": "clear the retraining pause flag; the next scheduled run proceeds",
    "escalate": "mention the on-call group in Slack; no system change",
}


def describe_action(action: str, params: dict) -> str:
    """
    Describe the effect of an action for the approval card's dry run.

    Parameters
    ----------
    action : str
        Action name.
    params : dict
        Parameters.

    Returns
    -------
    description : str
        Human-readable effect.
    """
    template = DESCRIPTIONS_DICT.get(action)
    if template is None:
        return f"{action} is not an allowlisted action and will be rejected"
    try:
        return template.format(**params)
    except KeyError:
        return template


def approval_is_stale(approved_at: str | None) -> bool:
    """One-line helper telling whether an approval is too old to start an action."""
    if approved_at is None:
        return False
    return datetime.now(UTC) - datetime.fromisoformat(approved_at) > APPROVAL_TTL


class ActionBackend(Protocol):
    """System operations behind each action."""

    def restart_service(self, service: str) -> dict: ...
    def scale_service(self, service: str, replicas: int) -> dict: ...
    def rollback_model(self) -> dict: ...
    def set_retraining_paused(self, o_paused: bool) -> dict: ...


# ============= Compose backend =============


class ComposeBackend:
    """Docker SDK, `docker compose`, the model-server admin API and Redis."""

    def __init__(
        self,
        docker_client: Any,
        model_admin_url: str,
        admin_token: str,
        redis_client: Any,
        compose_dir: Path = REPO_ROOT,
        run_command=subprocess.run,
    ):
        """
        Bind the backend to its clients.

        Parameters
        ----------
        docker_client : docker.DockerClient
            Docker client.
        model_admin_url : str
            Model server base URL.
        admin_token : str
            Model server admin token.
        redis_client : redis.Redis
            Redis client.
        compose_dir : Path
            Directory holding the Compose files.
        run_command : Callable
            `subprocess.run`, injectable for tests.
        """
        self.compose_dict = EXECUTOR_CONFIG["compose"]
        self.docker_client = docker_client
        self.model_admin_url = model_admin_url.rstrip("/")
        self.admin_token = admin_token
        self.redis_client = redis_client
        self.compose_dir = compose_dir
        self.run_command = run_command
        self.name_pattern = re.compile(self.compose_dict["container_name_pattern"])

    def containers(self, service: str) -> list:
        """Containers of a Compose service whose names pass the explicit name allowlist."""
        container_list = self.docker_client.containers.list(
            all=True,
            filters={
                "label": [
                    f"com.docker.compose.project={self.compose_dict['project']}",
                    f"com.docker.compose.service={service}",
                ]
            },
        )
        allowed_list = [c for c in container_list if self.name_pattern.match(c.name)]
        if len(allowed_list) != len(container_list):
            raise ToolInputError(f"container names for {service} fail the name allowlist")
        if not allowed_list:
            raise ToolInputError(f"no container found for service {service}")
        return allowed_list

    def restart_service(self, service: str) -> dict:
        """Restart every container of a service."""
        names_list = []
        for container in self.containers(service):
            container.restart(timeout=self.compose_dict["restart_timeout_seconds"])
            names_list.append(container.name)
        return {"restarted": names_list}

    def scale_command(self, service: str, replicas: int) -> list[str]:
        """The fixed argument list of the scale command; never passed through a shell."""
        command_list = ["docker", "compose", "-p", self.compose_dict["project"]]
        for compose_file in self.compose_dict["files"]:
            command_list += ["-f", str(self.compose_dir / compose_file)]
        return [
            *command_list,
            "--profile",
            self.compose_dict["profile"],
            "up",
            "-d",
            "--no-deps",
            "--no-recreate",
            "--scale",
            f"{service}={replicas}",
            service,
        ]

    def scale_service(self, service: str, replicas: int) -> dict:
        """Scale a service with `docker compose up --scale`."""
        completed = self.run_command(
            self.scale_command(service, replicas),
            capture_output=True,
            text=True,
            timeout=self.compose_dict["scale_timeout_seconds"],
            check=True,
        )
        return {"scaled_to": replicas, "stderr_tail": completed.stderr[-500:]}

    def rollback_model(self) -> dict:
        """Activate the previous registry version through the admin endpoint."""
        response = httpx.post(
            f"{self.model_admin_url}/admin/model",
            json={"version": "previous"},
            headers={"X-Admin-Token": self.admin_token},
            timeout=EXECUTOR_CONFIG["http_timeout_seconds"],
        )
        response.raise_for_status()
        return response.json()

    def set_retraining_paused(self, o_paused: bool) -> dict:
        """Set or clear the Redis pause flag."""
        key = EXECUTOR_CONFIG["retrain_paused_key"]
        if o_paused:
            self.redis_client.set(key, "1")
        else:
            self.redis_client.delete(key)
        return {"paused": o_paused}


# ============= Executor =============


class ActionExecutor:
    """Validates, optionally dry-runs, executes and audits remediation actions."""

    def __init__(self, backend: ActionBackend | None, db_path: Path | None = None):
        """
        Bind the executor to a backend.

        Parameters
        ----------
        backend : ActionBackend | None
            System operations; None allows only dry runs and escalation.
        db_path : Path | None
            Audit database; settings when None.
        """
        self.backend = backend
        self.db_path = db_path

    def dispatch(self, action: str, params: dict) -> dict:
        """Run one validated action on the backend."""
        if action == "escalate":
            return {"escalated": True}
        if self.backend is None:
            raise ToolInputError("no execution backend configured")
        if action == "restart_service":
            return self.backend.restart_service(params["service"])
        if action == "scale_service":
            return self.backend.scale_service(params["service"], int(params["replicas"]))
        if action == "rollback_model":
            return self.backend.rollback_model()
        if action == "pause_retraining":
            return self.backend.set_retraining_paused(True)
        if action == "resume_retraining":
            return self.backend.set_retraining_paused(False)
        raise ToolInputError(f"action {action!r} has no implementation")

    def start_refusal(self, incident_id: str, approved_at: str | None) -> tuple[str, dict] | None:
        """
        Reserve the action of an incident, or explain why it must not start.

        Parameters
        ----------
        incident_id : str
            Incident id. An incident proposes a single action, and a proposal from an MCP
            client gets an incident id of its own.
        approved_at : str | None
            ISO time of the approval.

        Returns
        -------
        refusal : tuple[str, dict] | None
            None when the action is reserved and may run. Otherwise the audit event and the
            outcome: the stored one when an earlier attempt finished, `outcome: unknown` when
            it never reported, or an error when the approval is too old to start anything.
        """
        if approval_is_stale(approved_at) and get_action_run(incident_id, self.db_path) is None:
            return "execution_rejected", {
                "ok": False,
                "error": "the approval expired before the action started",
            }
        earlier = reserve_action(incident_id, self.db_path)
        if earlier is None:
            return None
        if earlier["finished_at"] is not None:
            return "execution_repeat_refused", {**earlier["result"], "repeated": True}
        return "execution_repeat_refused", {
            "ok": False,
            "outcome": "unknown",
            "repeated": True,
            "error": f"an attempt started at {earlier['started_at']} never reported a result; "
            "it is not repeated",
        }

    def execute(
        self,
        incident_id: str,
        action: str,
        params: dict,
        approver: str | None,
        o_dry_run: bool = False,
        o_enable_boundary_validation: bool = True,
        approved_at: str | None = None,
    ) -> dict:
        """
        Execute an approved action, at most once per incident. The action is reserved before
        it runs, so a repeat after a crash, a second click or a second process gets the
        earlier outcome instead of a second effect.

        Parameters
        ----------
        incident_id : str
            Incident id, for the audit rows.
        action : str
            Action name.
        params : dict
            Parameters.
        approver : str | None
            Slack user id of the approver.
        o_dry_run : bool
            Describe without changing anything.
        o_enable_boundary_validation : bool
            Re-validate at execution time; off only in the security evaluation.
        approved_at : str | None
            ISO time of the approval; an approval older than `APPROVAL_TTL` starts nothing.

        Returns
        -------
        result : dict
            `{ok, action, params, dry_run, detail | error, duration_ms}`, with
            `repeated: True` when nothing ran because of an earlier attempt, and
            `outcome: unknown` when that attempt never reported a result.
        """
        started = time.monotonic()
        try:
            if o_enable_boundary_validation:
                params = validate_action(action, params)
        except ToolInputError as error:
            write_audit(
                incident_id,
                "execution_rejected",
                action=action,
                params=params,
                approver=approver,
                result={"error": str(error)},
                db_path=self.db_path,
            )
            return {
                "ok": False,
                "action": action,
                "params": params,
                "dry_run": o_dry_run,
                "error": str(error),
                "duration_ms": 0,
            }

        refusal = None if o_dry_run else self.start_refusal(incident_id, approved_at)
        if refusal is not None:
            event, outcome = refusal
            write_audit(
                incident_id,
                event,
                action=action,
                params=params,
                approver=approver,
                result=outcome,
                db_path=self.db_path,
            )
            return {
                "action": action,
                "params": params,
                "dry_run": False,
                "duration_ms": 0,
                **outcome,
            }

        write_audit(
            incident_id,
            "execution_started",
            action=action,
            params=params,
            approver=approver,
            detail={"dry_run": o_dry_run},
            db_path=self.db_path,
        )
        if o_dry_run:
            outcome = {"ok": True, "detail": {"dry_run": describe_action(action, params)}}
        else:
            try:
                outcome = {"ok": True, "detail": self.dispatch(action, params)}
            # backend failures (Docker, HTTP, Redis, subprocess) are recorded, not raised
            except Exception as error:  # noqa: BLE001
                logger.exception("action failed", extra={"incident_id": incident_id})
                outcome = {"ok": False, "error": str(error)}
            finish_action(incident_id, outcome, self.db_path)
        duration_ms = int((time.monotonic() - started) * 1000)
        write_audit(
            incident_id,
            "execution_finished",
            action=action,
            params=params,
            approver=approver,
            result=outcome,
            duration_ms=duration_ms,
            db_path=self.db_path,
        )
        return {
            "action": action,
            "params": params,
            "dry_run": o_dry_run,
            "duration_ms": duration_ms,
            **outcome,
        }
