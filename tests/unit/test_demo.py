"""Tests for the end-to-end demo driver, with a fake harness standing in for the live stack."""

from types import SimpleNamespace

import pytest

from incidentpilot.common import status
from incidentpilot.eval.demo import demo_plan, midpoint_params, run_demo, summarize_incident
from incidentpilot.eval.manifest import load_fault_catalog

pytestmark = pytest.mark.unit


class FakeHarness:
    """Records every call and answers like a stack that diagnoses F3 and awaits approval."""

    def __init__(self, awaiting_approval: bool = True):
        self.calls_list: list[tuple] = []
        self.config = SimpleNamespace(injector_url="http://injector.test", injector_token="tok")
        self.http = SimpleNamespace(post=self.post)
        self.awaiting_approval = awaiting_approval

    def post(self, url, json, headers):
        self.calls_list.append(("inject", url, json, headers))
        return SimpleNamespace(raise_for_status=lambda: None)

    def clear(self):
        self.calls_list.append(("clear",))

    def wait_until_quiet(self):
        self.calls_list.append(("quiet",))
        return True

    def wait_for_settled(self, since):
        state = status.AWAITING_APPROVAL if self.awaiting_approval else status.ESCALATED
        return [{"id": "agent-1", "status": state}]

    def decide(self, incident_id, decision):
        self.calls_list.append(("decide", incident_id, decision))
        return {"accepted": True}

    def wait_for_closed(self, ids, since):
        return [
            {
                "id": "agent-1",
                "status": status.RESOLVED,
                "state_json": {
                    "diagnosis": {
                        "root_cause_category": "pipeline_stalled",
                        "confidence": "high",
                        "summary": "The worker stopped.",
                    },
                    "proposal": {
                        "action": "restart_service",
                        "params": {"service": "feature-worker"},
                    },
                    "postmortem_path": "postmortems/agent-1.md",
                },
            }
        ]


def test_the_plan_uses_the_catalog_midpoint_and_rejects_unknown_faults():
    """A demo incident is a normal plan item whose magnitude is the middle of the catalog range."""
    magnitude = load_fault_catalog()["faults"]["F1"]["magnitude"]
    planned = demo_plan("F1")

    assert planned["fault_id"] == "F1" and planned["split"] == "demo"
    assert planned["distractor"] is None
    assert planned["params"] == {magnitude["param"]: (magnitude["min"] + magnitude["max"]) // 2}
    with pytest.raises(ValueError, match="unknown fault"):
        demo_plan("F99")


@pytest.mark.parametrize(
    ("magnitude", "expected"),
    [
        (
            {"param": "latency_ms", "kind": "int_range", "min": 300, "max": 1500},
            {"latency_ms": 900},
        ),
        ({"param": "x", "kind": "float_range", "min": 2.0, "max": 8.0}, {"x": 5.0}),
        ({"param": "c", "kind": "choice", "choices": ["a", "b"]}, {"c": "a"}),
    ],
)
def test_midpoint_params_by_kind(magnitude, expected):
    """Integer ranges give an integer, float ranges a float, choices the first option."""
    assert midpoint_params(magnitude) == expected


def test_a_demo_run_restores_injects_approves_and_summarizes():
    """The sequence is clear, inject, approve, close, clear; the summary names the postmortem."""
    harness, lines_list = FakeHarness(), []

    result = run_demo(harness, "F3", o_auto_approve=True, emit=lines_list.append)

    kinds = [call[0] for call in harness.calls_list]
    assert kinds == ["clear", "quiet", "inject", "decide", "clear"]
    inject = harness.calls_list[2]
    assert inject[1] == "http://injector.test/inject" and inject[3] == {"X-Injector-Token": "tok"}
    assert inject[2]["fault_id"] == "F3"
    assert harness.calls_list[3] == ("decide", "agent-1", "approve")
    assert result["decisions"]["agent-1"] == {"accepted": True}
    text = "\n".join(lines_list)
    assert "incident agent-1: resolved" in text and "postmortems/agent-1.md" in text
    assert "pipeline_stalled" in text


def test_without_auto_approve_the_demo_waits_for_a_human_and_never_decides():
    """The Slack path leaves the decision to the approver."""
    harness, lines_list = FakeHarness(), []

    run_demo(harness, "F3", o_auto_approve=False, emit=lines_list.append)

    assert "decide" not in [call[0] for call in harness.calls_list]
    assert any("approve it in Slack" in line for line in lines_list)


def test_an_incident_that_needs_no_approval_is_reported_as_such():
    """An escalation is closed without a decision."""
    harness, lines_list = FakeHarness(awaiting_approval=False), []

    run_demo(harness, "F1", o_auto_approve=True, emit=lines_list.append)

    assert "decide" not in [call[0] for call in harness.calls_list]
    assert any("needs no approval" in line for line in lines_list)


def test_summary_of_an_incident_without_a_diagnosis_is_one_line():
    """A failed incident has nothing else to say."""
    assert summarize_incident({"id": "x", "status": "failed"}) == ["incident x: failed"]
