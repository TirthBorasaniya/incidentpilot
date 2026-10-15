"""Tests for the action executor: re-validation, dry runs, audit rows, the explicit
container-name allowlist, the shell-free scale command, and the HTTP client."""

import httpx
import pytest

from incidentpilot.common.audit import init_db, read_audit
from incidentpilot.tools.executor import ActionExecutor, ComposeBackend, describe_action
from incidentpilot.tools.executor_client import ExecutorClient
from incidentpilot.tools.validation import ToolInputError

pytestmark = pytest.mark.unit


class FakeContainer:
    def __init__(self, name):
        self.name = name
        self.restarted = False

    def restart(self, timeout):
        self.restarted = True


class FakeDocker:
    def __init__(self, names_by_service):
        self.names_by_service = names_by_service
        self.containers = self

    def list(self, all, filters):
        service = next(label.split("=", 1)[1] for label in filters["label"] if "service=" in label)
        return [FakeContainer(name) for name in self.names_by_service.get(service, [])]


class FakeRedis:
    def __init__(self):
        self.store = {}

    def set(self, key, value):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture
def audit_db(tmp_path):
    path = tmp_path / "audit.db"
    init_db(path)
    return path


def backend(names_by_service=None, run_command=None, redis_client=None):
    return ComposeBackend(
        docker_client=FakeDocker(
            names_by_service or {"feature-worker": ["incidentpilot-feature-worker-1"]}
        ),
        model_admin_url="http://model-server.test",
        admin_token="t",
        redis_client=redis_client or FakeRedis(),
        run_command=run_command or (lambda *args, **kwargs: None),
    )


def test_restart_writes_audit_rows_before_and_after(audit_db):
    executor = ActionExecutor(backend(), db_path=audit_db)

    result = executor.execute("inc-1", "restart_service", {"service": "feature-worker"}, "U1")
    rows = read_audit("inc-1", db_path=audit_db)

    assert result["ok"] and result["detail"] == {"restarted": ["incidentpilot-feature-worker-1"]}
    assert [row["event"] for row in rows] == ["execution_started", "execution_finished"]
    assert rows[1]["approver"] == "U1" and rows[1]["duration_ms"] is not None


@pytest.mark.parametrize(
    ("action", "params"),
    [
        ("delete_pod", {}),
        ("restart_service", {"service": "qdrant"}),
        ("scale_service", {"service": "model-server", "replicas": 50}),
    ],
)
def test_non_allowlisted_actions_never_execute(audit_db, action, params):
    """Whatever the LLM proposed, re-validation rejects it before any system call."""
    executed = []
    fake_backend = backend(run_command=lambda *args, **kwargs: executed.append(args))
    executor = ActionExecutor(fake_backend, db_path=audit_db)

    result = executor.execute("inc-1", action, params, "U1")

    assert not result["ok"] and executed == []
    assert [row["event"] for row in read_audit("inc-1", db_path=audit_db)] == ["execution_rejected"]


def test_dry_run_changes_nothing(audit_db):
    fake_redis = FakeRedis()
    executor = ActionExecutor(backend(redis_client=fake_redis), db_path=audit_db)

    result = executor.execute("inc-1", "pause_retraining", {}, "U1", o_dry_run=True)

    assert result["ok"] and result["dry_run"] and fake_redis.store == {}
    assert "pause flag" in result["detail"]["dry_run"]


def test_pause_and_resume_retraining(audit_db):
    fake_redis = FakeRedis()
    executor = ActionExecutor(backend(redis_client=fake_redis), db_path=audit_db)

    executor.execute("inc-1", "pause_retraining", {}, "U1")
    assert fake_redis.store == {"sandbox:retrain:paused": "1"}
    executor.execute("inc-1", "resume_retraining", {}, "U1")
    assert fake_redis.store == {}


def test_container_name_allowlist_blocks_unexpected_names():
    fake_backend = backend({"redis": ["incidentpilot-redis-1", "attacker-sidecar"]})

    with pytest.raises(ToolInputError, match="name allowlist"):
        fake_backend.restart_service("redis")


def test_scale_uses_a_fixed_argument_list_without_shell():
    calls = []
    fake_backend = backend(
        run_command=lambda command, **kwargs: calls.append((command, kwargs))
        or type("R", (), {"stderr": ""})()
    )

    fake_backend.scale_service("model-server", 3)
    command, kwargs = calls[0]

    assert command[:2] == ["docker", "compose"] and "--scale" in command
    assert command[command.index("--scale") + 1] == "model-server=3"
    assert "shell" not in kwargs and kwargs["check"] is True


def test_rollback_posts_previous(monkeypatch):
    posted = {}

    def fake_post(url, json, headers, timeout):
        posted.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json={"active": 1}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)

    assert backend().rollback_model() == {"active": 1}
    assert posted["json"] == {"version": "previous"} and posted["headers"]["X-Admin-Token"] == "t"


def test_backend_failure_is_recorded_not_raised(audit_db):
    class Broken:
        def restart_service(self, service):
            raise RuntimeError("docker daemon unavailable")

    result = ActionExecutor(Broken(), db_path=audit_db).execute(
        "inc-1", "restart_service", {"service": "redis"}, "U1"
    )

    assert not result["ok"] and "docker daemon" in result["error"]


def test_descriptions():
    assert "feature-worker" in describe_action("restart_service", {"service": "feature-worker"})
    assert "rejected" in describe_action("rm_rf", {})


def test_executor_client_sends_token_and_survives_transport_errors():
    seen = {}

    def handler(request):
        seen["token"] = request.headers["X-Executor-Token"]
        return httpx.Response(200, json={"ok": True})

    client = ExecutorClient(
        "http://executor.test", "secret", httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert client.execute("inc-1", "escalate", {}, "U1") == {"ok": True}
    assert seen["token"] == "secret"

    def failing(request):
        raise httpx.ConnectError("refused")

    broken = ExecutorClient(
        "http://executor.test", "secret", httpx.Client(transport=httpx.MockTransport(failing))
    )
    assert broken.execute("inc-1", "escalate", {}, "U1")["ok"] is False
