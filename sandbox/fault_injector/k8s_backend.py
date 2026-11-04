"""Kubernetes implementation of the fault backend: Deployments and the CronJob through the API,
Toxiproxy and Redis through their Services, the shared volumes for model and data faults, and
the two platform faults only a cluster has, a crash loop from bad configuration and an OOM
kill from a lowered memory limit."""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import redis

from sandbox.common.env import env_str
from sandbox.fault_injector import toxiproxy
from sandbox.model_server.model import build_corrupted_model
from sandbox.model_server.registry import ModelRegistry

# ============= Constants =============

INJECTOR_SOURCE = "fault-injector"
INJECTED_BATCH_GLOB = "batch_inj_*.jsonl"
HTTP_TIMEOUT_SECONDS = 10.0
MODEL_SERVER = "model-server"
MODEL_SERVER_PORT = 8080
FEATURE_WORKER = "feature-worker"
RETRAIN_CRONJOB = "retrain-job"
REFRESH_ENV_NAME = "REFRESH_INTERVAL_SECONDS"
# the healthy values below must match sandbox/k8s/deployments.yaml; a test compares them
HEALTHY_REFRESH_INTERVAL = "30"
HEALTHY_MEMORY_LIMIT = "256Mi"
HEALTHY_MEMORY_REQUEST = "128Mi"
LEAK_MB_PER_SECOND = 4.0
ROLLOUT_TIMEOUT_SECONDS = 180.0
ROLLOUT_POLL_SECONDS = 2.0
REDIS_WAIT_SECONDS = 60.0
LOG_SINK_COMMAND = ["/bin/sh", "-c", "cat >> /proc/1/fd/1"]


class KubernetesFaultBackend:
    """Fault operations against the `sandbox` namespace."""

    def __init__(
        self,
        apps_api: Any,
        batch_api: Any,
        core_api: Any,
        namespace: str,
        toxiproxy_url: str,
        redis_url: str,
        registry_dir: str,
        training_dir: str,
        admin_token: str,
        exec_fn: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        """
        Bind the backend to the cluster, its Services and its volumes.

        Parameters
        ----------
        apps_api : kubernetes.client.AppsV1Api
            Deployments and their scale subresource.
        batch_api : kubernetes.client.BatchV1Api
            The retraining CronJob and the Jobs made from it.
        core_api : kubernetes.client.CoreV1Api
            Pods and pod exec.
        namespace : str
            Namespace of the sandbox.
        toxiproxy_url : str
            Toxiproxy API URL, through its Service.
        redis_url : str
            Direct Redis URL, through its Service.
        registry_dir : str
            Mounted model registry volume.
        training_dir : str
            Mounted training data volume.
        admin_token : str
            Model server admin token.
        exec_fn : Callable | None
            `kubernetes.stream.stream`, injectable for tests.
        sleep : Callable[[float], None]
            Sleep function, injectable for tests.
        clock : Callable[[], float]
            Monotonic clock, injectable for tests.
        """
        self.apps_api = apps_api
        self.batch_api = batch_api
        self.core_api = core_api
        self.namespace = namespace
        self.toxiproxy_url = toxiproxy_url
        self.redis_url = redis_url
        self.registry = ModelRegistry(registry_dir)
        self.training_dir = Path(training_dir)
        self.admin_headers = {"X-Admin-Token": admin_token}
        self.exec_fn = exec_fn
        self.sleep = sleep
        self.clock = clock
        self.leak_enabled = False

    @classmethod
    def from_env(cls) -> "KubernetesFaultBackend":
        """Build the backend from the in-cluster service account, or from a kubeconfig."""
        from kubernetes import client, config, stream
        from kubernetes.config.config_exception import ConfigException

        try:
            config.load_incluster_config()
        except ConfigException:
            config.load_kube_config()
        namespace = env_str("K8S_NAMESPACE", "sandbox")
        return cls(
            client.AppsV1Api(),
            client.BatchV1Api(),
            client.CoreV1Api(),
            namespace,
            toxiproxy_url=env_str("TOXIPROXY_URL", f"http://toxiproxy.{namespace}.svc:8474"),
            redis_url=env_str("REDIS_URL", f"redis://redis.{namespace}.svc:6379/0"),
            registry_dir=env_str("MODEL_REGISTRY_DIR", "/models"),
            training_dir=env_str("TRAINING_DATA_DIR", "/data/training"),
            admin_token=env_str("MODEL_SERVER_ADMIN_TOKEN", ""),
            exec_fn=stream.stream,
        )

    # ============= Workloads =============

    def pods(self, service: str) -> list[Any]:
        """One-line helper listing the pods labelled `app=<service>`."""
        listing = self.core_api.list_namespaced_pod(self.namespace, label_selector=f"app={service}")
        return list(listing.items)

    def wait_available(self, name: str, replicas: int) -> None:
        """
        Wait until a Deployment has rolled out `replicas` ready pods.

        Parameters
        ----------
        name : str
            Deployment name.
        replicas : int
            Expected number of ready replicas.

        Raises
        ------
        RuntimeError
            If the rollout does not finish within the timeout.
        """
        deadline = self.clock() + ROLLOUT_TIMEOUT_SECONDS
        while self.clock() < deadline:
            deployment = self.apps_api.read_namespaced_deployment(name, self.namespace)
            status = deployment.status
            if (
                (status.observed_generation or 0) >= deployment.metadata.generation
                and (status.replicas or 0) == replicas
                and (status.updated_replicas or 0) == replicas
                and (status.available_replicas or 0) == replicas
            ):
                return
            self.sleep(ROLLOUT_POLL_SECONDS)
        raise RuntimeError(f"deployment {name} did not roll out {replicas} replicas in time")

    def scale(self, name: str, replicas: int) -> None:
        """One-line helper patching a Deployment's scale subresource."""
        self.apps_api.patch_namespaced_deployment_scale(
            name, self.namespace, {"spec": {"replicas": replicas}}
        )

    def stop_service(self, service: str, signal: str) -> None:
        """Scale a Deployment to zero; for SIGKILL also delete its pods without a grace period."""
        pod_names_list = [pod.metadata.name for pod in self.pods(service)]
        self.scale(service, 0)
        if signal == "SIGKILL":
            for pod_name in pod_names_list:
                self.core_api.delete_namespaced_pod(
                    pod_name, self.namespace, grace_period_seconds=0
                )

    def ensure_running(self, service: str) -> None:
        """Scale a Deployment back to one replica; Redis is also waited for."""
        self.scale(service, 1)
        if service == "redis":
            self.wait_for_redis()

    def restart_service(self, service: str) -> None:
        """Roll a Deployment, or start a one-off Job from the retraining CronJob."""
        if service == RETRAIN_CRONJOB:
            self.run_cronjob_now(service)
            return
        self.apps_api.patch_namespaced_deployment(
            service,
            self.namespace,
            {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {"kubectl.kubernetes.io/restartedAt": str(self.clock())}
                        }
                    }
                }
            },
        )

    def run_cronjob_now(self, name: str) -> None:
        """Create a Job from a CronJob's template, as `kubectl create job --from` does."""
        from kubernetes import client

        cronjob = self.batch_api.read_namespaced_cron_job(name, self.namespace)
        job_spec = client.ApiClient().sanitize_for_serialization(cronjob.spec.job_template.spec)
        self.batch_api.create_namespaced_job(
            self.namespace,
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"generateName": f"{name}-manual-", "labels": {"app": name}},
                "spec": job_spec,
            },
        )

    def model_server_urls(self) -> list[str]:
        """Return the admin base URL of every running model-server pod."""
        return [
            f"http://{pod.status.pod_ip}:{MODEL_SERVER_PORT}"
            for pod in self.pods(MODEL_SERVER)
            if pod.status.phase == "Running" and pod.status.pod_ip
        ]

    # ============= Network =============

    def add_latency_toxic(self, latency_ms: int) -> None:
        """Add downstream latency on the Redis proxy."""
        toxiproxy.add_latency_toxic(self.toxiproxy_url, latency_ms)

    def remove_toxics(self) -> None:
        """Remove every toxic from the Redis proxy."""
        toxiproxy.remove_toxics(self.toxiproxy_url)

    # ============= Redis =============

    def _redis(self) -> redis.Redis:
        """One-line helper returning a Redis client."""
        return redis.Redis.from_url(self.redis_url, socket_timeout=5)

    def wait_for_redis(self) -> None:
        """Wait until Redis answers PING."""
        deadline = self.clock() + REDIS_WAIT_SECONDS
        while self.clock() < deadline:
            try:
                if self._redis().ping():
                    return
            except (redis.RedisError, OSError):
                self.sleep(1)
        raise RuntimeError("redis did not become ready")

    def set_key(self, key: str, value: str) -> None:
        """Set a control key."""
        self._redis().set(key, value)

    def delete_key(self, key: str) -> None:
        """Delete a control key."""
        self._redis().delete(key)

    # ============= Model =============

    def load_corrupted_model(self, mode: str) -> int:
        """Register a corrupted version and activate it through the admin endpoint."""
        version = self.registry.register(build_corrupted_model(mode), source=INJECTOR_SOURCE)
        httpx.post(
            f"{self.model_server_urls()[0]}/admin/model",
            json={"version": version},
            headers=self.admin_headers,
            timeout=HTTP_TIMEOUT_SECONDS,
        ).raise_for_status()
        return version

    def restore_good_model(self) -> None:
        """Re-activate the most recent version in the history not produced by the injector."""
        state_dict = self.registry.state()
        good_list = [
            version
            for version in state_dict["history"]
            if state_dict["versions"][str(version)]["source"] != INJECTOR_SOURCE
        ]
        if good_list and state_dict["active"] != good_list[-1]:
            self.registry.activate(good_list[-1])

    def enable_leak(self, rate_mb_per_second: float) -> None:
        """Enable the leak on every model-server pod."""
        for url in self.model_server_urls():
            httpx.post(
                f"{url}/admin/leak",
                json={"rate_mb_per_second": rate_mb_per_second},
                headers=self.admin_headers,
                timeout=HTTP_TIMEOUT_SECONDS,
            ).raise_for_status()
        self.leak_enabled = True

    def reset_model_server(self) -> None:
        """Scale model-server back to one replica, and roll it if a leak was applied."""
        self.scale(MODEL_SERVER, 1)
        if self.leak_enabled:
            self.restart_service(MODEL_SERVER)
            self.leak_enabled = False

    # ============= Data and logs =============

    def write_training_batch(self, name: str, content: str) -> None:
        """Write a batch into the training input volume."""
        (self.training_dir / name).write_text(content)

    def remove_injected_batches(self) -> bool:
        """Delete injected batches; returns whether any existed."""
        batch_list = list(self.training_dir.glob(INJECTED_BATCH_GLOB))
        for path in batch_list:
            path.unlink()
        return bool(batch_list)

    def write_log_lines(self, service: str, lines_list: list[str]) -> None:
        """
        Append lines to the stdout of a service's first pod, which is where its logs are read.

        Parameters
        ----------
        service : str
            Service whose pod receives the lines.
        lines_list : list[str]
            JSON log lines. A service with no running pod, such as the retraining job between
            runs, receives nothing.
        """
        pods_list = [pod for pod in self.pods(service) if pod.status.phase == "Running"]
        if not pods_list or self.exec_fn is None:
            return
        response = self.exec_fn(
            self.core_api.connect_get_namespaced_pod_exec,
            pods_list[0].metadata.name,
            self.namespace,
            command=LOG_SINK_COMMAND,
            stderr=True,
            stdin=True,
            stdout=True,
            tty=False,
            _preload_content=False,
        )
        response.write_stdin("".join(line + "\n" for line in lines_list))
        response.close()

    # ============= Kubernetes-only faults =============

    def container_patch(self, container: str, **fields: Any) -> dict:
        """One-line helper building a strategic merge patch for one container."""
        return {"spec": {"template": {"spec": {"containers": [{"name": container, **fields}]}}}}

    def apply_platform_fault(self, fault_id: str, params: dict) -> None:
        """
        Apply F9 or F10.

        Parameters
        ----------
        fault_id : str
            `F9` patches an invalid refresh interval into feature-worker, so it crash-loops;
            `F10` lowers the model-server memory limit and enables the leak, so it is
            OOM-killed.
        params : dict
            `bad_refresh_interval` for F9, `memory_limit_mib` for F10.
        """
        if fault_id == "F9":
            self.apps_api.patch_namespaced_deployment(
                FEATURE_WORKER,
                self.namespace,
                self.container_patch(
                    FEATURE_WORKER,
                    env=[{"name": REFRESH_ENV_NAME, "value": str(params["bad_refresh_interval"])}],
                ),
            )
        elif fault_id == "F10":
            limit_mib = int(params["memory_limit_mib"])
            self.apps_api.patch_namespaced_deployment(
                MODEL_SERVER,
                self.namespace,
                self.container_patch(
                    MODEL_SERVER,
                    resources={
                        "limits": {"memory": f"{limit_mib}Mi"},
                        "requests": {"memory": f"{min(limit_mib, 128)}Mi"},
                    },
                ),
            )
            self.wait_available(MODEL_SERVER, 1)
            self.enable_leak(LEAK_MB_PER_SECOND)
        else:
            raise ValueError(f"{fault_id} is not a platform fault")

    def clear_platform_faults(self) -> None:
        """
        Restore the healthy configuration, whatever state the injector remembers.

        The cluster is the source of truth: each Deployment is read and patched back only if
        it differs from the healthy values, so a restarted injector still cleans up.
        """
        worker = self.apps_api.read_namespaced_deployment(FEATURE_WORKER, self.namespace)
        env_dict = {
            item.name: item.value for item in worker.spec.template.spec.containers[0].env or []
        }
        if env_dict.get(REFRESH_ENV_NAME) != HEALTHY_REFRESH_INTERVAL:
            self.apps_api.patch_namespaced_deployment(
                FEATURE_WORKER,
                self.namespace,
                self.container_patch(
                    FEATURE_WORKER,
                    env=[{"name": REFRESH_ENV_NAME, "value": HEALTHY_REFRESH_INTERVAL}],
                ),
            )
            self.wait_available(FEATURE_WORKER, 1)

        server = self.apps_api.read_namespaced_deployment(MODEL_SERVER, self.namespace)
        limits_dict = server.spec.template.spec.containers[0].resources.limits or {}
        if limits_dict.get("memory") != HEALTHY_MEMORY_LIMIT:
            self.apps_api.patch_namespaced_deployment(
                MODEL_SERVER,
                self.namespace,
                self.container_patch(
                    MODEL_SERVER,
                    resources={
                        "limits": {"memory": HEALTHY_MEMORY_LIMIT},
                        "requests": {"memory": HEALTHY_MEMORY_REQUEST},
                    },
                ),
            )
            self.wait_available(MODEL_SERVER, 1)
            self.leak_enabled = False
