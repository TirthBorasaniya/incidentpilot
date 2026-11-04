"""Tests for the Kubernetes fault backend and F9 and F10, against a fake cluster."""

import json
from types import SimpleNamespace

import httpx
import pytest

from sandbox.fault_injector import k8s_backend
from sandbox.fault_injector.faults import FaultInjector
from sandbox.fault_injector.k8s_backend import (
    HEALTHY_MEMORY_LIMIT,
    HEALTHY_REFRESH_INTERVAL,
    REFRESH_ENV_NAME,
    KubernetesFaultBackend,
)

pytestmark = pytest.mark.unit


def make_deployment(name: str, env: dict | None = None, memory: str = "256Mi"):
    container = SimpleNamespace(
        name=name,
        env=[SimpleNamespace(name=key, value=value) for key, value in (env or {}).items()],
        resources=SimpleNamespace(limits={"memory": memory}, requests={"memory": "128Mi"}),
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(generation=1),
        spec=SimpleNamespace(
            template=SimpleNamespace(spec=SimpleNamespace(containers=[container]))
        ),
        status=SimpleNamespace(
            observed_generation=1, replicas=1, updated_replicas=1, available_replicas=1
        ),
    )


class FakeApps:
    """Deployments that apply the patch shapes the backend sends and roll out after N reads."""

    def __init__(self, polls_to_converge: int = 0):
        self.deployments = {
            "feature-worker": make_deployment("feature-worker", {REFRESH_ENV_NAME: "30"}),
            "model-server": make_deployment("model-server"),
        }
        self.patches_list: list[tuple[str, dict]] = []
        self.scales_list: list[tuple[str, int]] = []
        self.polls_to_converge = polls_to_converge
        self.pending: dict[str, int] = {}

    def patch_namespaced_deployment(self, name, namespace, body):
        assert namespace == "sandbox"
        self.patches_list.append((name, body))
        deployment = self.deployments[name]
        for patch in body["spec"]["template"].get("spec", {}).get("containers", []):
            container = deployment.spec.template.spec.containers[0]
            for item in patch.get("env", []):
                container.env = [SimpleNamespace(name=item["name"], value=item["value"])]
            if "resources" in patch:
                container.resources = SimpleNamespace(
                    limits=patch["resources"]["limits"], requests=patch["resources"]["requests"]
                )
        deployment.metadata.generation += 1
        self.pending[name] = self.polls_to_converge

    def patch_namespaced_deployment_scale(self, name, namespace, body):
        self.scales_list.append((name, body["spec"]["replicas"]))

    def read_namespaced_deployment(self, name, namespace):
        deployment = self.deployments[name]
        remaining = self.pending.get(name, 0)
        if remaining > 0:
            self.pending[name] = remaining - 1
            deployment.status.observed_generation = deployment.metadata.generation - 1
        else:
            deployment.status.observed_generation = deployment.metadata.generation
        return deployment


class FakeCore:
    def __init__(self, pods_by_app: dict[str, list[tuple[str, str, str | None]]]):
        self.pods_by_app = pods_by_app
        self.deleted_list: list[tuple[str, int]] = []
        self.exec_calls_list: list[str] = []

    def list_namespaced_pod(self, namespace, label_selector):
        app = label_selector.split("=", 1)[1]
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    metadata=SimpleNamespace(name=name),
                    status=SimpleNamespace(phase=phase, pod_ip=ip),
                )
                for name, phase, ip in self.pods_by_app.get(app, [])
            ]
        )

    def delete_namespaced_pod(self, name, namespace, grace_period_seconds):
        self.deleted_list.append((name, grace_period_seconds))

    def connect_get_namespaced_pod_exec(self):  # pragma: no cover - passed by reference only
        raise AssertionError("called directly")


class FakeBatch:
    def __init__(self):
        self.created_list: list[dict] = []

    def read_namespaced_cron_job(self, name, namespace):
        from kubernetes import client

        template = client.V1PodTemplateSpec(
            spec=client.V1PodSpec(
                restart_policy="Never", containers=[client.V1Container(name="retrain", image="x")]
            )
        )
        return client.V1CronJob(
            spec=client.V1CronJobSpec(
                schedule="*/5 * * * *",
                job_template=client.V1JobTemplateSpec(spec=client.V1JobSpec(template=template)),
            )
        )

    def create_namespaced_job(self, namespace, body):
        self.created_list.append(body)


def make_backend(tmp_path, apps=None, core=None, exec_fn=None):
    ticks = iter(range(0, 10_000, 10))
    backend = KubernetesFaultBackend(
        apps or FakeApps(),
        FakeBatch(),
        core or FakeCore({"model-server": [("ms-1", "Running", "10.0.0.5")]}),
        "sandbox",
        toxiproxy_url="http://toxiproxy.test:8474",
        redis_url="redis://redis.test:6379/0",
        registry_dir=str(tmp_path / "models"),
        training_dir=str(tmp_path / "training"),
        admin_token="t",
        exec_fn=exec_fn,
        sleep=lambda seconds: None,
        clock=lambda: next(ticks),
    )
    (tmp_path / "training").mkdir(exist_ok=True)
    return backend


# ============= Workload faults =============


def test_stopping_a_service_scales_it_to_zero(tmp_path):
    """F3 and F7 scale the Deployment to zero; SIGKILL also removes pods without grace."""
    core = FakeCore({"feature-worker": [("fw-1", "Running", "10.0.0.7")]})
    apps = FakeApps()
    backend = make_backend(tmp_path, apps, core)

    backend.stop_service("feature-worker", "SIGTERM")
    assert apps.scales_list == [("feature-worker", 0)] and core.deleted_list == []

    backend.stop_service("feature-worker", "SIGKILL")
    assert apps.scales_list[-1] == ("feature-worker", 0) and core.deleted_list == [("fw-1", 0)]


def test_ensure_running_scales_back_up_and_waits_only_for_redis(tmp_path, monkeypatch):
    """The worker is not waited for, because with F9 active it cannot become ready yet."""
    apps = FakeApps()
    backend = make_backend(tmp_path, apps)
    waited_list: list[str] = []
    monkeypatch.setattr(backend, "wait_for_redis", lambda: waited_list.append("redis"))

    backend.ensure_running("feature-worker")
    backend.ensure_running("redis")

    assert apps.scales_list == [("feature-worker", 1), ("redis", 1)]
    assert waited_list == ["redis"]


def test_restart_rolls_a_deployment_and_starts_a_job_for_the_cronjob(tmp_path):
    """The retraining CronJob has no pod to roll, so a one-off Job runs from its template."""
    apps = FakeApps()
    backend = make_backend(tmp_path, apps)

    backend.restart_service("model-server")
    backend.restart_service("retrain-job")

    annotations = apps.patches_list[0][1]["spec"]["template"]["metadata"]["annotations"]
    assert "kubectl.kubernetes.io/restartedAt" in annotations
    [job] = backend.batch_api.created_list
    assert job["metadata"]["generateName"] == "retrain-job-manual-" and job["kind"] == "Job"
    assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"


# ============= F9 and F10 =============


@pytest.mark.parametrize("bad_value", ["thirty", "-5", "0x1e"])
def test_f9_patches_an_invalid_refresh_interval_into_the_worker(tmp_path, bad_value):
    """The invalid value reaches the container environment; clearing restores 30."""
    apps = FakeApps()
    backend = make_backend(tmp_path, apps)

    backend.apply_platform_fault("F9", {"bad_refresh_interval": bad_value})
    [(name, body)] = apps.patches_list
    container = body["spec"]["template"]["spec"]["containers"][0]
    assert name == "feature-worker"
    assert container == {
        "name": "feature-worker",
        "env": [{"name": REFRESH_ENV_NAME, "value": bad_value}],
    }

    backend.clear_platform_faults()
    restored = apps.patches_list[-1][1]["spec"]["template"]["spec"]["containers"][0]
    assert restored["env"] == [{"name": REFRESH_ENV_NAME, "value": HEALTHY_REFRESH_INTERVAL}]


def test_f10_lowers_the_limit_waits_for_the_rollout_then_starts_the_leak(tmp_path, monkeypatch):
    """The leak starts only after the new pod is ready, on the running pods only."""
    apps = FakeApps(polls_to_converge=2)
    core = FakeCore({"model-server": [("ms-1", "Running", "10.0.0.5"), ("ms-2", "Pending", None)]})
    backend = make_backend(tmp_path, apps, core)
    posted_list: list[tuple[str, dict]] = []

    def fake_post(url, json, headers, timeout):
        posted_list.append((url, json))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(k8s_backend.httpx, "post", fake_post)

    backend.apply_platform_fault("F10", {"memory_limit_mib": 192})

    resources = apps.patches_list[0][1]["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert resources == {"limits": {"memory": "192Mi"}, "requests": {"memory": "128Mi"}}
    assert posted_list == [("http://10.0.0.5:8080/admin/leak", {"rate_mb_per_second": 4.0})]
    assert backend.leak_enabled


def test_a_rollout_that_never_finishes_is_an_error(tmp_path):
    """The wait is bounded; a stuck rollout raises instead of hanging the injector."""
    backend = make_backend(tmp_path, FakeApps(polls_to_converge=10_000))
    backend.apps_api.patch_namespaced_deployment(
        "model-server", "sandbox", {"spec": {"template": {}}}
    )

    with pytest.raises(RuntimeError, match="did not roll out"):
        backend.wait_available("model-server", 1)


def test_clear_reads_the_cluster_and_is_idempotent(tmp_path):
    """Healthy Deployments are left alone; faulty ones are restored even after a restart."""
    apps = FakeApps()
    backend = make_backend(tmp_path, apps)

    backend.clear_platform_faults()
    assert apps.patches_list == []

    apps.deployments["model-server"] = make_deployment("model-server", memory="192Mi")
    backend.clear_platform_faults()
    restored = apps.patches_list[-1][1]["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert restored["limits"] == {"memory": HEALTHY_MEMORY_LIMIT}
    backend.clear_platform_faults()
    assert len(apps.patches_list) == 1


def test_only_f9_and_f10_are_platform_faults(tmp_path):
    """Other fault ids are refused rather than silently ignored."""
    with pytest.raises(ValueError, match="not a platform fault"):
        make_backend(tmp_path).apply_platform_fault("F3", {})


# ============= Logs and data =============


def test_log_lines_are_written_to_the_stdout_of_a_running_pod(tmp_path):
    """Noise reaches the pod's log through exec, where the Kubernetes reader will find it."""
    written_list: list[str] = []
    calls_list: list[dict] = []

    class Stream:
        def write_stdin(self, text):
            written_list.append(text)

        def close(self):
            pass

    def exec_fn(function, pod, namespace, **kwargs):
        calls_list.append({"pod": pod, "namespace": namespace, **kwargs})
        return Stream()

    core = FakeCore({"traffic-gen": [("tg-1", "Running", "10.0.0.9")]})
    backend = make_backend(tmp_path, core=core, exec_fn=exec_fn)

    backend.write_log_lines("traffic-gen", ['{"event": "a"}', '{"event": "b"}'])
    backend.write_log_lines("retrain-job", ['{"event": "c"}'])

    assert written_list == ['{"event": "a"}\n{"event": "b"}\n']
    assert calls_list[0]["pod"] == "tg-1" and calls_list[0]["command"][-1].endswith("/proc/1/fd/1")
    assert len(calls_list) == 1


def test_training_batches_are_written_and_removed(tmp_path):
    """The injected batch goes to the shared training volume and is cleaned up by name."""
    backend = make_backend(tmp_path)
    backend.write_training_batch("batch_inj_1.jsonl", "x\n")
    (tmp_path / "training" / "batch_0000.jsonl").write_text("keep\n")

    assert backend.remove_injected_batches() is True
    assert [path.name for path in (tmp_path / "training").iterdir()] == ["batch_0000.jsonl"]
    assert backend.remove_injected_batches() is False


# ============= Through the injector =============


def test_the_injector_records_ground_truth_for_f9_and_f10(tmp_path, monkeypatch):
    """F9 and F10 are accepted on the kubernetes backend, with their expected alert recorded."""
    apps = FakeApps()
    backend = make_backend(tmp_path, apps)
    monkeypatch.setattr(backend, "enable_leak", lambda rate: None)
    manifest_path = tmp_path / "faults.jsonl"
    injector = FaultInjector(backend, manifest_path, "kubernetes")

    planned = {
        "incident_id": "kubernetes-heldout-F9-00",
        "fault_id": "F9",
        "split": "heldout",
        "seed": 1,
        "params": {"bad_refresh_interval": "thirty"},
        "distractor": None,
    }
    entry = injector.inject(planned)
    assert entry.expected_alerts == ["PodCrashLooping"] and entry.backend == "kubernetes"
    injector.active_entry = None
    entry = injector.inject(
        {**planned, "incident_id": "kubernetes-heldout-F10-00", "fault_id": "F10",
         "params": {"memory_limit_mib": 200}}
    )  # fmt: skip

    assert entry.expected_alerts == ["PodOOMKilled"]
    rows = [json.loads(line) for line in manifest_path.read_text().splitlines()]
    assert [row["fault_id"] for row in rows] == ["F9", "F10"]
