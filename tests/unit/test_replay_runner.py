"""Tests for replay input reconstruction and prediction extraction."""

import json
from datetime import UTC, datetime

import pytest

from incidentpilot.eval.predictions import graph_prediction, live_latency_seconds
from incidentpilot.eval.replay_runner import pinned_eval_ts, recorded_alerts
from incidentpilot.replay.backend import load_recording
from tests.unit.graph_harness import raw_alert
from tests.unit.test_sandbox_faults import write_recording

pytestmark = pytest.mark.unit


def test_recorded_alerts_follow_the_live_grouping(tmp_path):
    """Only alerts of the reproduced agent incident are replayed, deduplicated."""
    write_recording(tmp_path, "2026-10-01T12:00:00+00:00")
    alert = {
        key: value
        for key, value in raw_alert("ServiceDown", "redis").items()
        if key != "received_at"
    }
    other = {**alert, "fingerprint": "fp-other"}
    webhooks = [
        {
            "received_at": "2026-10-01T12:00:05+00:00",
            "incident_id": "a",
            "payload": {"alerts": [alert]},
        },
        {
            "received_at": "2026-10-01T12:00:15+00:00",
            "incident_id": "a",
            "payload": {"alerts": [alert]},
        },
        {
            "received_at": "2026-10-01T12:00:20+00:00",
            "incident_id": "b",
            "payload": {"alerts": [other]},
        },
    ]
    (tmp_path / "webhooks.jsonl").write_text("".join(json.dumps(row) + "\n" for row in webhooks))
    meta = {"eval_ts": [None], "agent_incident_ids": ["a", "b"]}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    recording = load_recording(tmp_path)

    alerts = recorded_alerts(recording)

    assert [item["fingerprint"] for item in alerts] == ["fp-ServiceDown"]
    assert pinned_eval_ts(recording, alerts) == datetime(2026, 10, 1, 11, 59, 55, tzinfo=UTC)


def test_live_latency_from_meta():
    meta = {
        "live_timing": {
            "agent_incidents": [
                {
                    "first_alert_at": "2026-10-01T12:00:00+00:00",
                    "diagnosed_at": "2026-10-01T12:00:42+00:00",
                }
            ]
        }
    }

    assert live_latency_seconds(meta) == 42.0
    assert live_latency_seconds({}) is None


def test_graph_prediction_fields():
    state = {
        "diagnosis": {"root_cause_category": "capacity", "claims": [], "root_alert": "X"},
        "proposal": {"action": "escalate", "params": {}},
        "runbook_hits": [{"runbook_id": "a"}, {"runbook_id": "b"}],
        "evidence_list": [{"evidence_id": "ev-1"}],
        "llm_calls": [{"malformed_first": True}, {"malformed_first": False}],
    }
    stats = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "per_model_tokens": {"llama-3.1-8b-instant": {"prompt": 10, "completion": 5}},
    }

    prediction = graph_prediction(state, stats, 3.0)

    assert prediction["runbook_ranking"] == ["a", "b"]
    assert prediction["malformed_outputs"] == 1 and prediction["structured_calls"] == 2
    assert prediction["cost_usd"] > 0
