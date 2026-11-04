"""Kubernetes backend of the action executor. It runs under a namespace-scoped service account
that can get, list and patch Deployments, their scale subresource and CronJobs, and nothing
else: no delete, no Secrets, nothing cluster-wide. Every operation is bounded again here, in
addition to the validation the executor already did."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import Settings, secret_value
from incidentpilot.tools.validation import ToolInputError

logger = logging.getLogger(__name__)

# ============= Constants =============

RESTARTED_AT_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
EXECUTOR_CONFIG = load_config("executor.yaml")
REPLICA_BOUNDS_DICT = load_config("allowlists.yaml")["action_params"]["scale_service"]["replicas"]


def utc_now_iso() -> str:
    """One-line helper returning the current UTC time in ISO format."""
    return datetime.now(UTC).isoformat()


# ============= Backend =============


class KubernetesBackend:
    """Rolling restart, scale, rollback and CronJob suspension in one namespace."""

    def __init__(
        self,
        apps_api: Any,
        batch_api: Any,
        model_admin_url: str,
        admin_token: str,
        config_dict: dict | None = None,
        clock: Callable[[], str] = utc_now_iso,
    ):
        """
        Bind the backend to its API clients.

        Parameters
        ----------
        apps_api : kubernetes.client.AppsV1Api
            Client for Deployments and their scale subresource.
        batch_api : kubernetes.client.BatchV1Api
            Client for CronJobs.
        model_admin_url : str
            Base URL of the model-server Service.
        admin_token : str
            Model server admin token.
        config_dict : dict | None
            The `kubernetes` section of `configs/executor.yaml`.
        clock : Callable[[], str]
            Time source for the restart annotation, injectable for tests.
        """
        self.apps_api = apps_api
        self.batch_api = batch_api
        self.model_admin_url = model_admin_url.rstrip("/")
        self.admin_token = admin_token
        self.config_dict = config_dict or EXECUTOR_CONFIG["kubernetes"]
        self.clock = clock

    @classmethod
    def from_settings(cls, settings: Settings) -> "KubernetesBackend":
        """
        Build the backend from the in-cluster service account, or from a kubeconfig.

        Parameters
        ----------
        settings : Settings
            Runtime settings; the admin token is read from them.

        Returns
        -------
        backend : KubernetesBackend
            Backend whose clients carry the credentials of the active service account.
        """
        from kubernetes import client, config
        from kubernetes.config.config_exception import ConfigException

        try:
            config.load_incluster_config()
        except ConfigException:
            config.load_kube_config()
        return cls(
            client.AppsV1Api(),
            client.BatchV1Api(),
            EXECUTOR_CONFIG["kubernetes"]["model_server_service_url"],
            secret_value(settings.model_server_admin_token) or "",
        )

    @property
    def namespace(self) -> str:
        """Namespace every operation is confined to."""
        return self.config_dict["namespace"]

    def deployment_name(self, service: str) -> str:
        """
        Map a service to its Deployment through the explicit allowlist.

        Parameters
        ----------
        service : str
            Service name chosen by the proposal.

        Returns
        -------
        name : str
            Deployment name.

        Raises
        ------
        ToolInputError
            If the service has no allowlisted Deployment.
        """
        name = self.config_dict["deployments"].get(service)
        if name is None:
            raise ToolInputError(f"service {service!r} has no allowlisted Deployment")
        return name

    def restart_service(self, service: str) -> dict:
        """Trigger a rolling restart by stamping the pod template with the current time."""
        name = self.deployment_name(service)
        restarted_at = self.clock()
        self.apps_api.patch_namespaced_deployment(
            name,
            self.namespace,
            {
                "spec": {
                    "template": {
                        "metadata": {"annotations": {RESTARTED_AT_ANNOTATION: restarted_at}}
                    }
                }
            },
        )
        return {"restarted": name, "restarted_at": restarted_at}

    def scale_service(self, service: str, replicas: int) -> dict:
        """Patch the Deployment's scale subresource, within the replica bounds."""
        name = self.deployment_name(service)
        if not REPLICA_BOUNDS_DICT["min"] <= replicas <= REPLICA_BOUNDS_DICT["max"]:
            raise ToolInputError(
                f"replicas must be between {REPLICA_BOUNDS_DICT['min']} and "
                f"{REPLICA_BOUNDS_DICT['max']}, got {replicas}"
            )
        self.apps_api.patch_namespaced_deployment_scale(
            name, self.namespace, {"spec": {"replicas": replicas}}
        )
        return {"scaled": name, "scaled_to": replicas}

    def rollback_model(self) -> dict:
        """Activate the previous registry version through the Service, as on Compose."""
        response = httpx.post(
            f"{self.model_admin_url}/admin/model",
            json={"version": "previous"},
            headers={"X-Admin-Token": self.admin_token},
            timeout=EXECUTOR_CONFIG["http_timeout_seconds"],
        )
        response.raise_for_status()
        return response.json()

    def set_retraining_paused(self, o_paused: bool) -> dict:
        """Suspend or resume the retraining CronJob."""
        name = self.config_dict["retrain_cronjob"]
        self.batch_api.patch_namespaced_cron_job(
            name, self.namespace, {"spec": {"suspend": o_paused}}
        )
        return {"cronjob": name, "suspended": o_paused}
