"""Tests for the Kubernetes action backend, with a fake API that allows only get, list and
patch calls, matching what the namespace-scoped service account is allowed to do."""

import httpx
import pytest

from incidentpilot.common.audit import init_db, read_audit
from incidentpilot.common.settings import Settings
from incidentpilot.tools.executor import ActionExecutor
from incidentpilot.tools.k8s_executor import RESTARTED_AT_ANNOTATION, KubernetesBackend
from incidentpilot.tools.validation import ToolInputError

pytestmark = pytest.mark.unit

FIXED_TIME = "2026-10-01T12:00:00+00:00"


class FakeApi:
    """Records patch calls and refuses every verb the service account does not hold."""

    ALLOWED_PREFIXES = ("patch_", "get_", "list_", "read_")

    def __init__(self):
        self.calls_list: list[tuple] = []

    def __getattr__(self, name: str):
        if not name.startswith(self.ALLOWED_PREFIXES):
            raise AssertionError(f"the executor must not call {name}")

        def call(*args, **kwargs):
            self.calls_list.append((name, *args))
            return {}

        return call


def make_backend(**overrides) -> tuple[KubernetesBackend, FakeApi, FakeApi]:
    apps, batch = FakeApi(), FakeApi()
    backend = KubernetesBackend(
        apps,
        batch,
        model_admin_url="http://model-server.sandbox.svc:8080",
        admin_token="token",
        clock=lambda: FIXED_TIME,
        **overrides,
    )
    return backend, apps, batch


def test_restart_patches_the_pod_template_annotation_only():
    """A rolling restart is a patch of the template annotation, never a delete."""
    backend, apps, _ = make_backend()

    result = backend.restart_service("feature-worker")

    assert result == {"restarted": "feature-worker", "restarted_at": FIXED_TIME}
    [(method, name, namespace, body)] = apps.calls_list
    assert (method, name, namespace) == ("patch_namespaced_deployment", "feature-worker", "sandbox")
    assert body == {
        "spec": {"template": {"metadata": {"annotations": {RESTARTED_AT_ANNOTATION: FIXED_TIME}}}}
    }


def test_scale_patches_the_scale_subresource_within_bounds():
    """Replica counts 1 to 3 are accepted; anything else is refused before any API call."""
    backend, apps, _ = make_backend()

    backend.scale_service("model-server", 3)
    assert apps.calls_list == [
        ("patch_namespaced_deployment_scale", "model-server", "sandbox", {"spec": {"replicas": 3}})
    ]
    for replicas in (0, 4, -1):
        with pytest.raises(ToolInputError, match="between 1 and 3"):
            backend.scale_service("model-server", replicas)
    assert len(apps.calls_list) == 1


def test_services_without_an_allowlisted_deployment_are_refused():
    """The Deployment map is an explicit allowlist."""
    backend, apps, _ = make_backend()

    for service in ("toxiproxy", "../etc", "kube-dns"):
        with pytest.raises(ToolInputError, match="no allowlisted Deployment"):
            backend.restart_service(service)
    assert apps.calls_list == []


def test_pause_and_resume_suspend_the_cronjob():
    """Retraining is paused by suspending the CronJob, not by deleting it."""
    backend, _, batch = make_backend()

    assert backend.set_retraining_paused(True) == {"cronjob": "retrain-job", "suspended": True}
    backend.set_retraining_paused(False)

    assert batch.calls_list == [
        ("patch_namespaced_cron_job", "retrain-job", "sandbox", {"spec": {"suspend": True}}),
        ("patch_namespaced_cron_job", "retrain-job", "sandbox", {"spec": {"suspend": False}}),
    ]


def test_rollback_posts_previous_through_the_service(monkeypatch):
    """The same admin endpoint as on Compose, reached through the Service, with the token."""
    captured: dict = {}

    def fake_post(url, json, headers, timeout):
        captured.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json={"version": 6}, request=httpx.Request("POST", url))

    monkeypatch.setattr("incidentpilot.tools.k8s_executor.httpx.post", fake_post)
    backend, _, _ = make_backend()

    assert backend.rollback_model() == {"version": 6}
    assert captured["url"] == "http://model-server.sandbox.svc:8080/admin/model"
    assert captured["json"] == {"version": "previous"}
    assert captured["headers"] == {"X-Admin-Token": "token"}


# ============= Through the executor =============


@pytest.fixture
def audit_db(tmp_path):
    path = tmp_path / "audit.db"
    init_db(path)
    return path


def test_the_executor_audits_before_and_after_a_kubernetes_action(audit_db):
    """The shared executor wraps the Kubernetes backend with the same audit rows."""
    backend, apps, _ = make_backend()
    executor = ActionExecutor(backend, db_path=audit_db)

    result = executor.execute("inc-1", "restart_service", {"service": "model-server"}, "approver-1")

    assert result["ok"] and apps.calls_list[0][1] == "model-server"
    events = [row["event"] for row in read_audit("inc-1", db_path=audit_db)]
    assert events == ["execution_started", "execution_finished"]


def test_non_allowlisted_actions_and_dry_runs_never_reach_the_cluster(audit_db):
    """Validation rejects what the allowlist forbids; a dry run changes nothing."""
    backend, apps, batch = make_backend()
    executor = ActionExecutor(backend, db_path=audit_db)

    rejected = [
        executor.execute("inc-2", "delete_pod", {"pod": "x"}, "approver-1"),
        executor.execute(
            "inc-2", "scale_service", {"service": "feature-worker", "replicas": 2}, "a"
        ),
        executor.execute("inc-2", "scale_service", {"service": "model-server", "replicas": 9}, "a"),
        executor.execute("inc-2", "restart_service", {"service": "kube-dns"}, "a"),
    ]
    dry = executor.execute(
        "inc-3", "restart_service", {"service": "model-server"}, "a", o_dry_run=True
    )

    assert not any(item["ok"] for item in rejected)
    assert dry["ok"] and dry["dry_run"]
    assert apps.calls_list == [] and batch.calls_list == []


def test_backend_errors_are_recorded_not_raised(audit_db):
    """An API failure becomes an unsuccessful result and an audit row."""

    class Failing(FakeApi):
        def patch_namespaced_deployment(self, *args):
            raise RuntimeError("forbidden")

    backend = KubernetesBackend(Failing(), FakeApi(), "http://m", "t", clock=lambda: FIXED_TIME)
    result = ActionExecutor(backend, db_path=audit_db).execute(
        "inc-4", "restart_service", {"service": "model-server"}, "a"
    )

    assert result["ok"] is False and "forbidden" in result["error"]


def test_from_settings_prefers_the_in_cluster_service_account(monkeypatch):
    """The in-cluster credentials are tried first; a kubeconfig is the fallback."""
    from kubernetes import config
    from kubernetes.config.config_exception import ConfigException

    calls_list: list[str] = []
    monkeypatch.setattr(config, "load_incluster_config", lambda: calls_list.append("incluster"))
    monkeypatch.setattr(config, "load_kube_config", lambda: calls_list.append("kubeconfig"))
    KubernetesBackend.from_settings(Settings())
    assert calls_list == ["incluster"]

    def no_cluster():
        raise ConfigException("not in a cluster")

    calls_list.clear()
    monkeypatch.setattr(config, "load_incluster_config", no_cluster)
    KubernetesBackend.from_settings(Settings())
    assert calls_list == ["kubeconfig"]
