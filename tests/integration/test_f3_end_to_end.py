"""SPEC 9 integration test: with the sandbox up, inject F3, assert the alert fires, run the
agent in-process against the live stack, assert a pipeline_stalled diagnosis, an approval
card posted to a Slack double, and that approving restarts the worker and verification
passes. Needs the sandbox, Qdrant indexed, GROQ_API_KEY, and the Docker socket."""

import json
import os
import sqlite3
import time
from datetime import UTC, datetime

import docker
import pytest
import redis
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from incidentpilot.common.audit import init_db, log_incident
from incidentpilot.common.cache import DiskCache
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.live_setup import build_harness
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.runtime import build_live_deps
from incidentpilot.tools.context import ToolContext, use_tool_context
from incidentpilot.tools.executor import ActionExecutor, ComposeBackend
from incidentpilot.tools.logs import FileLogReader
from incidentpilot.tools.slack import SlackNotifier

pytestmark = [pytest.mark.integration, pytest.mark.slow]

APPROVER = "U-INTEGRATION"
POLL_SECONDS = 5


class RecordingSlack:
    def __init__(self):
        self.calls_list = []

    def chat_postMessage(self, **kwargs):  # noqa: N802
        self.calls_list.append(kwargs)
        return {"ok": True, "ts": str(len(self.calls_list))}

    def chat_update(self, **kwargs):  # noqa: N802
        self.calls_list.append(kwargs)
        return {"ok": True}


def firing_alert(harness, alert_name: str, timeout_seconds: float) -> dict | None:
    """Wait for the alert in Alertmanager's API format, as the webhook would deliver it."""
    import httpx

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = httpx.get("http://localhost:9093/api/v2/alerts", params={"active": "true"})
        for alert in response.json():
            if alert["labels"].get("alertname") == alert_name:
                return {
                    "status": "firing",
                    "labels": alert["labels"],
                    "annotations": alert["annotations"],
                    "startsAt": alert["startsAt"],
                    "endsAt": alert["endsAt"],
                    "generatorURL": alert.get("generatorURL", ""),
                    "fingerprint": alert["fingerprint"],
                    "received_at": datetime.now(UTC).isoformat(),
                }
        time.sleep(POLL_SECONDS)
    return None


def test_f3_diagnose_approve_restart_verify(live_config, tmp_path):
    if not os.environ.get("GROQ_API_KEY"):
        pytest.skip("GROQ_API_KEY is not set")
    harness = build_harness(o_record=False)
    harness.clear()
    assert harness.wait_until_quiet()
    harness.http.post(
        f"{harness.config.injector_url}/inject",
        json={
            "incident_id": "itest-f3-e2e",
            "fault_id": "F3",
            "split": "acceptance",
            "seed": 0,
            "params": {"stop_signal": "SIGTERM"},
            "distractor": None,
        },
        headers={"X-Injector-Token": harness.config.injector_token},
    ).raise_for_status()

    try:
        alert = firing_alert(
            harness, "FeatureStalenessHigh", live_config["fault_alert_timeouts"]["F3"]
        )
        assert alert is not None, "FeatureStalenessHigh did not fire"

        settings = get_settings()
        slack = RecordingSlack()
        context = ToolContext(
            prometheus_url=live_config["prometheus_url"],
            log_reader=FileLogReader(REPO_ROOT / live_config["sandbox_log_dir"]),
            profile="sandbox",
        )
        db_path = tmp_path / "incidents.db"
        init_db(db_path)
        log_incident("itest-f3", "FeatureStalenessHigh", {}, {}, db_path=db_path)
        deps = build_live_deps(
            settings,
            DiskCache(settings.llm_cache_dir),
            tool_context=context,
            notifier=SlackNotifier(slack, "#incidents"),
        )
        deps.db_path = db_path
        deps.memory_writer = None
        deps.approver_ids = frozenset({APPROVER})
        deps.executor = ActionExecutor(
            ComposeBackend(
                docker_client=docker.from_env(),
                model_admin_url="http://localhost:8080",
                admin_token=os.environ.get("MODEL_SERVER_ADMIN_TOKEN", ""),
                redis_client=redis.Redis(),
            ),
            db_path=db_path,
        )
        graph = build_graph(
            SqliteSaver(sqlite3.connect(tmp_path / "cp.db", check_same_thread=False))
        )
        config = {"configurable": {"thread_id": "itest-f3", "deps": deps}}

        with use_tool_context(context):
            paused = graph.invoke({"incident_id": "itest-f3", "alerts_raw": [alert]}, config=config)
            assert paused["diagnosis"]["root_cause_category"] == "pipeline_stalled"
            assert paused["proposal"]["action"] == "restart_service"
            assert any(
                "approve_action" in json.dumps(call.get("blocks")) for call in slack.calls_list
            )

            final_state = graph.invoke(
                Command(resume={"decision": "approve", "user_id": APPROVER}), config=config
            )
        assert final_state["execution"]["ok"]
        assert final_state["verification"]["recovered"]
    finally:
        harness.clear()
