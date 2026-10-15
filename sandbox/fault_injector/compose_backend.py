"""Docker Compose implementation of the fault backend: Docker SDK for containers,
Toxiproxy's HTTP API for network faults, Redis for traffic controls, and the shared
registry and training volumes for model and data faults."""

import time
from pathlib import Path

import docker
import httpx
import redis
from docker.errors import APIError, NotFound

from sandbox.model_server.model import build_corrupted_model
from sandbox.model_server.registry import ModelRegistry

# ============= Constants =============

INJECTOR_SOURCE = "fault-injector"
TOXIC_NAME = "feature_store_latency"
INJECTED_BATCH_GLOB = "batch_inj_*.jsonl"
REDIS_WAIT_SECONDS = 30.0
HTTP_TIMEOUT_SECONDS = 10.0
MODEL_SERVER_PORT = 8080


class ComposeFaultBackend:
    """Fault operations against the `incidentpilot` Compose project."""

    def __init__(
        self,
        project: str,
        toxiproxy_url: str,
        redis_url: str,
        registry_dir: str,
        training_dir: str,
        log_dir: str,
        admin_token: str,
    ):
        """
        Bind the backend to the Compose project and its volumes.

        Parameters
        ----------
        project : str
            Compose project name.
        toxiproxy_url : str
            Toxiproxy API base URL.
        redis_url : str
            Direct Redis URL (not through Toxiproxy).
        registry_dir : str
            Mounted model registry volume.
        training_dir : str
            Mounted training data volume.
        log_dir : str
            Mounted sandbox log volume.
        admin_token : str
            Model server admin token.
        """
        self.project = project
        self.docker_client = docker.from_env()
        self.toxiproxy_url = toxiproxy_url.rstrip("/")
        self.redis_url = redis_url
        self.registry = ModelRegistry(registry_dir)
        self.training_dir = Path(training_dir)
        self.log_dir = Path(log_dir)
        self.admin_headers = {"X-Admin-Token": admin_token}
        self.leak_enabled = False

    # ============= Containers =============

    def containers(self, service: str) -> list:
        """Return every container of a Compose service, ordered by container number."""
        container_list = self.docker_client.containers.list(
            all=True,
            filters={
                "label": [
                    f"com.docker.compose.project={self.project}",
                    f"com.docker.compose.service={service}",
                ]
            },
        )
        return sorted(
            container_list,
            key=lambda container: int(
                container.labels.get("com.docker.compose.container-number", "1")
            ),
        )

    def stop_service(self, service: str, signal: str) -> None:
        """Stop a service gracefully (SIGTERM) or kill it (SIGKILL)."""
        for container in self.containers(service):
            if signal == "SIGKILL":
                container.kill(signal="SIGKILL")
            else:
                container.stop(timeout=10)

    def ensure_running(self, service: str) -> None:
        """Start every stopped container of a service."""
        for container in self.containers(service):
            container.reload()
            if container.status != "running":
                container.start()
        if service == "redis":
            self._wait_for_redis()

    def restart_service(self, service: str) -> None:
        """Restart every container of a service."""
        for container in self.containers(service):
            container.restart(timeout=10)

    def model_server_urls(self) -> list[str]:
        """Return the admin base URL of every running model-server replica."""
        url_list = []
        for container in self.containers("model-server"):
            container.reload()
            if container.status != "running":
                continue
            for network in container.attrs["NetworkSettings"]["Networks"].values():
                if network.get("IPAddress"):
                    url_list.append(f"http://{network['IPAddress']}:{MODEL_SERVER_PORT}")
                    break
        return url_list

    # ============= Network =============

    def add_latency_toxic(self, latency_ms: int) -> None:
        """Add downstream latency on the Redis proxy."""
        response = httpx.post(
            f"{self.toxiproxy_url}/proxies/redis/toxics",
            json={
                "name": TOXIC_NAME,
                "type": "latency",
                "stream": "downstream",
                "toxicity": 1.0,
                "attributes": {"latency": latency_ms, "jitter": latency_ms // 10},
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()

    def remove_toxics(self) -> None:
        """Remove every toxic from the Redis proxy."""
        response = httpx.get(
            f"{self.toxiproxy_url}/proxies/redis/toxics", timeout=HTTP_TIMEOUT_SECONDS
        )
        response.raise_for_status()
        for toxic in response.json():
            httpx.delete(
                f"{self.toxiproxy_url}/proxies/redis/toxics/{toxic['name']}",
                timeout=HTTP_TIMEOUT_SECONDS,
            ).raise_for_status()

    # ============= Redis =============

    def _redis(self) -> redis.Redis:
        """One-line helper returning a Redis client."""
        return redis.Redis.from_url(self.redis_url, socket_timeout=5)

    def _wait_for_redis(self) -> None:
        """Wait until Redis answers PING."""
        deadline = time.monotonic() + REDIS_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                if self._redis().ping():
                    return
            except (redis.RedisError, OSError):
                time.sleep(1)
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
        url = self.model_server_urls()[0]
        httpx.post(
            f"{url}/admin/model",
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
        """Enable the leak on every model-server replica."""
        for url in self.model_server_urls():
            httpx.post(
                f"{url}/admin/leak",
                json={"rate_mb_per_second": rate_mb_per_second},
                headers=self.admin_headers,
                timeout=HTTP_TIMEOUT_SECONDS,
            ).raise_for_status()
        self.leak_enabled = True

    def reset_model_server(self) -> None:
        """Scale model-server back to one replica, and restart it if a leak was applied."""
        for container in self.containers("model-server")[1:]:
            try:
                container.remove(force=True)
            except (NotFound, APIError):
                continue
        if self.leak_enabled:
            self.restart_service("model-server")
            self.leak_enabled = False

    # ============= Data and logs =============

    def write_training_batch(self, name: str, content: str) -> None:
        """Write a batch into the training input directory."""
        (self.training_dir / name).write_text(content)

    def remove_injected_batches(self) -> bool:
        """Delete injected batches; returns whether any existed."""
        batch_list = list(self.training_dir.glob(INJECTED_BATCH_GLOB))
        for path in batch_list:
            path.unlink()
        return bool(batch_list)

    def write_log_lines(self, service: str, lines_list: list[str]) -> None:
        """Append lines to a service's JSON log."""
        with (self.log_dir / f"{service}.jsonl").open("a") as log_file:
            log_file.write("".join(line + "\n" for line in lines_list))

    # ============= Kubernetes-only faults =============

    def apply_platform_fault(self, fault_id: str, params: dict) -> None:
        """F9 and F10 exist only on Kubernetes."""
        raise ValueError(f"{fault_id} is a Kubernetes-only fault")

    def clear_platform_faults(self) -> None:
        """Nothing to clear on Compose."""
