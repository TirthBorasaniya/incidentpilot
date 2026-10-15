"""Tests for the original graph routed through the caching client."""

import json

import pytest

from incidentpilot.common.audit import get_incident, log_incident
from incidentpilot.graph.legacy import MALFORMED_FALLBACK_TEXT, run_legacy_graph
from incidentpilot.tools.context import ToolContext, use_tool_context
from incidentpilot.tools.logs import FileLogReader

pytestmark = pytest.mark.unit

DIAGNOSIS = (
    "ROOT CAUSE: worker stopped\nEVIDENCE:\n- no refresh\n"
    "RECOMMENDED ACTION: restart\nRUNBOOKS CONSULTED: none"
)


def tool_call_reply(name: str, arguments: dict) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3},
    }


@pytest.fixture
def context(tmp_path):
    sent_list: list[dict] = []
    tool_context = ToolContext(
        prometheus_url="http://prometheus.invalid",
        log_reader=FileLogReader(tmp_path),
        profile="pushgateway",
        slack_sink=sent_list.append,
    )
    tool_context.sent_list = sent_list
    return tool_context


def test_tool_call_then_diagnosis(make_llm, context, db_path, monkeypatch):
    """A tool call is executed, its event recorded, and the diagnosis persisted and posted."""
    monkeypatch.setenv("MAX_AGENT_ITERATIONS", "5")
    client, scripted = make_llm(
        [
            tool_call_reply(
                "query_logs", {"service": "feast-server", "pattern": "x", "window_minutes": 5}
            ),
            DIAGNOSIS,
        ]
    )
    log_incident("inc-1", "FeatureStalenessHigh", {}, {})

    with use_tool_context(context):
        final_state = run_legacy_graph(
            "inc-1", {"alertname": "FeatureStalenessHigh"}, {}, client, "m"
        )

    assert final_state["diagnosis"] == DIAGNOSIS
    assert context.events_list[0]["tool"] == "query_logs"
    assert context.sent_list[0]["text"] == DIAGNOSIS
    assert get_incident("inc-1")["status"] == "diagnosed"
    assert "tools" in scripted.requests_list[0]


def test_malformed_tool_call_falls_back(make_llm, context, db_path):
    """Unparseable tool arguments produce the documented fallback diagnosis."""
    reply = tool_call_reply("query_logs", {})
    reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{not json"
    client, _ = make_llm([reply])
    log_incident("inc-2", "X", {}, {})

    with use_tool_context(context):
        final_state = run_legacy_graph("inc-2", {"alertname": "X"}, {}, client, "m")

    assert final_state["diagnosis"] == MALFORMED_FALLBACK_TEXT
    assert final_state["malformed_count"] == 1


def test_rerun_is_served_from_cache(make_llm, context, db_path):
    """A second identical run makes no provider calls."""
    client, scripted = make_llm([DIAGNOSIS])
    log_incident("inc-3", "X", {}, {})

    with use_tool_context(context):
        run_legacy_graph("inc-3", {"alertname": "X"}, {}, client, "m")
        run_legacy_graph("inc-3", {"alertname": "X"}, {}, client, "m")

    assert len(scripted.requests_list) == 1
