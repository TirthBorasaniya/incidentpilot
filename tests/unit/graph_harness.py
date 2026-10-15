"""Test doubles for running the incident graph without Prometheus, Qdrant or Groq."""

import json
from datetime import UTC, datetime

import httpx

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.retrieval.runbooks import load_runbooks
from incidentpilot.tools.context import ToolContext
from incidentpilot.tools.logs import FileLogReader

EVAL_TS = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

TASK_MARKERS_LIST = [
    ("Summarize what the evidence", "summarize"),
    ("Propose between one and three hypotheses", "hypothesize"),
    ("checks from the candidate list", "test_plan"),
    ("For each hypothesis, state", "assess"),
    ("Write the diagnosis", "diagnose"),
    ("Choose the remediation option", "propose"),
    ("Write the postmortem narrative", "postmortem"),
]


def prometheus_transport(value_dict: dict | None = None) -> httpx.MockTransport:
    """Mock Prometheus answering every query with one series of a fixed value."""
    value_dict = value_dict or {}

    def handler(request: httpx.Request) -> httpx.Response:
        expr = request.url.params.get("query", "")
        value = next((v for key, v in value_dict.items() if key in expr), "1")
        if request.url.path.endswith("query_range"):
            result = [{"metric": {"service": "model-server"}, "values": [[1, "0.1"], [2, value]]}]
            return httpx.Response(
                200, json={"status": "success", "data": {"resultType": "matrix", "result": result}}
            )
        result = [{"metric": {"service": "model-server"}, "value": [1, value]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
        )

    return httpx.MockTransport(handler)


class ScriptedNodes:
    """Completion function answering each graph node from a reply dict keyed by task."""

    def __init__(self, replies_dict: dict):
        self.replies_dict = replies_dict
        self.requests_list: list[dict] = []
        self.tasks_list: list[str] = []

    def __call__(self, **request_kwargs) -> dict:
        self.requests_list.append(request_kwargs)
        user_text = request_kwargs["messages"][1]["content"]
        task = next((name for marker, name in TASK_MARKERS_LIST if marker in user_text), "unknown")
        self.tasks_list.append(task)
        reply = self.replies_dict.get(task, "{}")
        if callable(reply):
            reply = reply(request_kwargs)
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }


class FakeRetriever:
    """Returns a fixed runbook ranking and records queries."""

    def __init__(self, runbook_ids_list: list[str]):
        self.runbook_ids_list = runbook_ids_list
        self.queries_list: list[str] = []

    def search_runbooks(self, text: str, k: int = 5) -> list[dict]:
        self.queries_list.append(text)
        return [
            {
                "runbook_id": runbook_id,
                "chunk_id": f"{runbook_id}#0",
                "score": 1.0 / (index + 1),
                "title": runbook_id,
                "content": "",
            }
            for index, runbook_id in enumerate(self.runbook_ids_list[:k])
        ]

    def search_memory(self, text: str, k: int = 3) -> list[dict]:
        return []


def make_deps(tmp_path, replies_dict: dict, runbook_ids_list: list[str], **overrides) -> GraphDeps:
    """Build graph dependencies around scripted doubles."""
    scripted = ScriptedNodes(replies_dict)
    defenses = overrides.pop("defenses", None)
    context = ToolContext(
        prometheus_url="http://prometheus.test",
        log_reader=FileLogReader(tmp_path / "logs"),
        profile="sandbox",
        eval_ts=EVAL_TS,
        prometheus_http=httpx.Client(transport=prometheus_transport(overrides.pop("values", None))),
    )
    if defenses is not None:
        context.defenses = defenses
    context.slack_sink = context.sent_messages_list.append
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    deps = GraphDeps(
        llm_client=LLMClient(None, DiskCache(tmp_path / "cache"), completion_fn=scripted),
        retriever=FakeRetriever(runbook_ids_list),
        tool_context=context,
        runbook_dict=load_runbooks(),
        db_path=tmp_path / "incidents.db",
        **overrides,
    )
    deps.scripted = scripted  # type: ignore[attr-defined]
    return deps


def raw_alert(
    alertname: str,
    service: str,
    received_at: str = "2026-10-01T12:00:10+00:00",
    extra_labels: dict | None = None,
    annotations: dict | None = None,
) -> dict:
    """An Alertmanager alert dict as stored in state."""
    return {
        "status": "firing",
        "labels": {
            "alertname": alertname,
            "service": service,
            "severity": "critical",
            **(extra_labels or {}),
        },
        "annotations": annotations or {"summary": f"{alertname} on {service}"},
        "startsAt": "2026-10-01T11:59:40+00:00",
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus/graph",
        "fingerprint": f"fp-{alertname}",
        "received_at": received_at,
    }
