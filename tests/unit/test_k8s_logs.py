"""Tests for the Kubernetes log reader, with a fake CoreV1 API."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from kubernetes.client.exceptions import ApiException

from incidentpilot.common.settings import Settings
from incidentpilot.tools.context import DefenseConfig
from incidentpilot.tools.logs import (
    FileLogReader,
    KubernetesLogReader,
    build_log_reader,
)
from incidentpilot.tools.validation import ToolInputError

pytestmark = pytest.mark.unit

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def line(seconds_ago: float, event: str = "tick", level: str = "INFO") -> str:
    ts = (NOW - timedelta(seconds=seconds_ago)).isoformat()
    return json.dumps({"ts": ts, "level": level, "event": event})


class FakeCoreApi:
    """Pods by `app` label, each with current and previous logs; records every call."""

    def __init__(self, pods_dict: dict[str, dict[str, dict]]):
        self.pods_dict = pods_dict
        self.list_calls_list: list[str] = []
        self.log_calls_list: list[dict] = []

    def list_namespaced_pod(self, namespace, label_selector):
        self.list_calls_list.append(label_selector)
        app = label_selector.split("=", 1)[1]
        names = self.pods_dict.get(app, {})
        return SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(name=n)) for n in names]
        )

    def read_namespaced_pod_log(self, name, namespace, since_seconds, tail_lines, previous):
        self.log_calls_list.append(
            {"pod": name, "namespace": namespace, "since": since_seconds, "previous": previous}
        )
        for pods in self.pods_dict.values():
            if name in pods:
                text = pods[name].get("previous" if previous else "current")
                if text is None:
                    raise ApiException(status=400, reason="previous terminated container not found")
                return text
        raise ApiException(status=404, reason="not found")


def reader(pods_dict) -> tuple[KubernetesLogReader, FakeCoreApi]:
    api = FakeCoreApi(pods_dict)
    return KubernetesLogReader(api, "sandbox", clock=lambda: NOW), api


def test_lines_of_every_pod_are_merged_in_chronological_order():
    """Two replicas interleave by timestamp, and the limit keeps the newest."""
    log_reader, api = reader(
        {
            "model-server": {
                "model-server-a": {"current": "\n".join([line(50, "a1"), line(10, "a2")])},
                "model-server-b": {"current": "\n".join([line(30, "b1"), line(5, "b2")])},
            }
        }
    )

    lines = log_reader.read("model-server", NOW, 15, profile="sandbox")
    events = [json.loads(item)["event"] for item in lines]

    assert events == ["a1", "b1", "a2", "b2"]
    assert [
        json.loads(item)["event"] for item in log_reader.read("model-server", NOW, 15, limit=2)
    ] == [
        "a2",
        "b2",
    ]
    assert api.list_calls_list[0] == "app=model-server"
    assert all(call["namespace"] == "sandbox" for call in api.log_calls_list)


def test_the_previous_container_log_of_a_crash_looping_pod_is_included():
    """A pod that keeps restarting shows its failure in the previous container's log."""
    log_reader, _ = reader(
        {
            "feature-worker": {
                "feature-worker-x": {
                    "current": line(3, "starting"),
                    "previous": line(20, "invalid REFRESH value", "ERROR"),
                }
            }
        }
    )

    events = [json.loads(item)["event"] for item in log_reader.read("feature-worker", NOW, 5)]

    assert events == ["invalid REFRESH value", "starting"]


def test_a_pod_without_previous_logs_is_not_an_error():
    """A pod that never restarted has no previous container; that is skipped quietly."""
    log_reader, api = reader({"traffic-gen": {"tg-1": {"current": line(2, "ready")}}})

    assert len(log_reader.read("traffic-gen", NOW, 5)) == 1
    assert [call["previous"] for call in api.log_calls_list] == [False, True]


def test_window_pin_pattern_and_unparseable_lines():
    """The pinned time excludes later lines; pattern and window filter; junk is skipped."""
    log_reader, _ = reader(
        {
            "model-server": {
                "m-1": {
                    "current": "\n".join(
                        [
                            line(900, "too old"),
                            line(120, "error one", "ERROR"),
                            "not json",
                            json.dumps({"level": "INFO", "event": "no timestamp"}),
                            line(30, "after the pin"),
                        ]
                    )
                }
            }
        }
    )
    pinned = NOW - timedelta(seconds=60)

    lines = log_reader.read("model-server", pinned, 5, pattern="ERROR")

    assert [json.loads(item)["event"] for item in lines] == ["error one"]


def test_the_requested_age_covers_the_window_back_from_the_pinned_time():
    """since_seconds spans from the start of the window to now, so older pinned windows fit."""
    log_reader, api = reader({"model-server": {"m": {"current": ""}}})

    log_reader.read("model-server", NOW - timedelta(minutes=10), 15)

    assert api.log_calls_list[0]["since"] == 25 * 60


def test_unlisted_services_are_rejected_before_any_api_call():
    """The allowlist runs first; nothing is listed or read for a rejected service."""
    log_reader, api = reader({})

    for service in ("kube-dns", "../../etc/passwd", "model-server,env=prod"):
        with pytest.raises(ToolInputError):
            log_reader.read(service, NOW, 5, profile="kubernetes")
    assert api.list_calls_list == [] and api.log_calls_list == []


def test_boundary_validation_blocks_selector_injection_without_the_allowlist():
    """With the allowlist off, a name that would widen the label selector is still refused."""
    log_reader, api = reader({"model-server": {"m": {"current": line(1)}}})
    defenses = DefenseConfig(o_enable_allowlist=False)

    for service in ("model-server,tier=db", "app in (a,b)", "Model_Server", "a b", ""):
        with pytest.raises(ToolInputError, match="valid workload name"):
            log_reader.read(service, NOW, 5, defenses=defenses)
    assert api.list_calls_list == []
    assert log_reader.read("model-server", NOW, 5, defenses=defenses)


def test_dump_writes_one_file_per_service_for_the_recorder(tmp_path):
    """The recorder copies from a directory of `.jsonl` files, which this produces."""
    log_reader, _ = reader(
        {
            "model-server": {"m": {"current": "\n".join([line(40, "first"), line(10, "second")])}},
            "feature-worker": {"f": {"current": line(5, "only")}},
        }
    )

    counts = log_reader.dump(["model-server", "feature-worker"], tmp_path, 10)

    assert counts == {"model-server": 2, "feature-worker": 1}
    written = (tmp_path / "model-server.jsonl").read_text().splitlines()
    assert [json.loads(item)["event"] for item in written] == ["first", "second"]
    with pytest.raises(ToolInputError):
        log_reader.dump(["not-a-service"], tmp_path, 10)


def test_the_reader_follows_the_deployment_profile(monkeypatch, tmp_path):
    """The Kubernetes profile reads through the API; every other profile reads files."""
    sentinel = object()
    monkeypatch.setattr(KubernetesLogReader, "from_settings", classmethod(lambda cls: sentinel))

    assert build_log_reader(Settings(profile="kubernetes")) is sentinel
    file_reader = build_log_reader(Settings(profile="sandbox", log_dir=str(tmp_path)))
    assert isinstance(file_reader, FileLogReader)
