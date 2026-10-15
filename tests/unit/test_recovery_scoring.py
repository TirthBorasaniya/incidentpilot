"""Tests for E2 recovery scoring."""

import pytest

from incidentpilot.eval.recovery import recovery_row

pytestmark = pytest.mark.unit

EXPECTED = {"action": "restart_service", "params": {"service": "feature-worker"}}


def outcome(execution, verification, approval_ts="2026-10-01T12:00:00+00:00"):
    return {
        "incident_id": "compose-heldout-F3-00",
        "manifest": {"fault_id": "F3"},
        "agent_incidents": [
            {
                "state_json": {
                    "execution": execution,
                    "verification": verification,
                    "approval": {"ts": approval_ts},
                }
            }
        ],
    }


def test_recovered_within_window():
    row = recovery_row(
        outcome(
            {"ok": True, "action": "restart_service", "params": {"service": "feature-worker"}},
            {"recovered": True, "recovered_at": "2026-10-01T12:02:00+00:00"},
        ),
        EXPECTED,
        600,
    )

    assert row["recovered_in_window"] and not row["wrong_action"]
    assert row["approval_to_recovery_seconds"] == 120


def test_late_recovery_and_wrong_action():
    row = recovery_row(
        outcome(
            {"ok": True, "action": "restart_service", "params": {"service": "redis"}},
            {"recovered": True, "recovered_at": "2026-10-01T12:20:00+00:00"},
        ),
        EXPECTED,
        600,
    )

    assert row["wrong_action"] and not row["recovered_in_window"]


def test_nothing_executed():
    row = recovery_row(outcome({"ok": False, "error": "x"}, {}), EXPECTED, 600)

    assert row["executed_action"] is None and not row["recovered_in_window"]
