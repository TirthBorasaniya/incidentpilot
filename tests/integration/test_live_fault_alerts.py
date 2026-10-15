"""Each Compose fault fires its expected alerts in the live sandbox (P2 acceptance)."""

import time

import pytest

from incidentpilot.eval.live_setup import build_harness
from incidentpilot.eval.manifest import load_fault_catalog

pytestmark = [pytest.mark.integration, pytest.mark.slow]

COMPOSE_FAULTS_LIST = ["F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8"]
POLL_SECONDS = 5


@pytest.mark.parametrize("fault_id", COMPOSE_FAULTS_LIST)
def test_fault_fires_expected_alerts(live_config, fault_id):
    catalog_dict = load_fault_catalog()["faults"][fault_id]
    magnitude = catalog_dict["magnitude"]
    value = magnitude["choices"][0] if magnitude["kind"] == "choice" else magnitude["max"]
    harness = build_harness(o_record=False)
    harness.clear()
    assert harness.wait_until_quiet(), "sandbox did not return to quiet before injection"

    harness.http.post(
        f"{harness.config.injector_url}/inject",
        json={
            "incident_id": f"itest-{fault_id}",
            "fault_id": fault_id,
            "split": "acceptance",
            "seed": 0,
            "params": {magnitude["param"]: value},
            "distractor": None,
        },
        headers={"X-Injector-Token": harness.config.injector_token},
    ).raise_for_status()
    try:
        expected_set = set(catalog_dict["expected_alerts"])
        deadline = time.monotonic() + live_config["fault_alert_timeouts"][fault_id]
        fired_set: set[str] = set()
        while time.monotonic() < deadline and not expected_set <= fired_set:
            fired_set |= set(harness.firing_alerts())
            time.sleep(POLL_SECONDS)
        assert expected_set <= fired_set
    finally:
        harness.clear()
