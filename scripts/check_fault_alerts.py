"""Acceptance check for P2: inject each catalog fault with a mid-range magnitude and
measure whether, and how fast, its expected alerts fire. Writes
results/sandbox_fault_alerts.json."""

import argparse
import time
from datetime import UTC, datetime

from dotenv import load_dotenv

from incidentpilot.common.config import load_config
from incidentpilot.common.results import write_results
from incidentpilot.eval.live_setup import build_harness
from incidentpilot.eval.manifest import load_fault_catalog

# ============= Constants =============

POLL_SECONDS = 5.0


def midpoint_params(magnitude_dict: dict) -> dict:
    """One-line helper choosing a deterministic mid-range magnitude."""
    if magnitude_dict["kind"] == "choice":
        return {magnitude_dict["param"]: magnitude_dict["choices"][0]}
    value = (magnitude_dict["min"] + magnitude_dict["max"]) / 2
    if magnitude_dict["kind"] == "int_range":
        value = int(value)
    return {magnitude_dict["param"]: value}


# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", default="compose", choices=["compose", "kubernetes"])
    args = parser.parse_args()

    live_dict = load_config("eval/live.yaml")
    catalog_dict = load_fault_catalog()
    harness = build_harness(o_record=False)
    rows_list = []

    for fault_id, fault_dict in catalog_dict["faults"].items():
        backend_name = "kubernetes" if args.backend == "kubernetes" else "compose"
        if backend_name not in fault_dict["backends"]:
            continue
        harness.clear()
        harness.wait_until_quiet()
        injected = time.monotonic()
        harness.http.post(
            f"{harness.config.injector_url}/inject",
            json={
                "incident_id": f"alertcheck-{args.backend}-{fault_id}",
                "fault_id": fault_id,
                "split": "acceptance",
                "seed": 0,
                "params": midpoint_params(fault_dict["magnitude"]),
                "distractor": None,
            },
            headers={"X-Injector-Token": harness.config.injector_token},
        ).raise_for_status()

        expected_set = set(fault_dict["expected_alerts"])
        fired_at_dict: dict[str, float] = {}
        deadline = injected + live_dict["fault_alert_timeouts"][fault_id]
        while time.monotonic() < deadline and set(fired_at_dict) < expected_set:
            for alert_name in harness.firing_alerts():
                if alert_name in expected_set and alert_name not in fired_at_dict:
                    fired_at_dict[alert_name] = round(time.monotonic() - injected, 1)
            time.sleep(POLL_SECONDS)
        unexpected_list = sorted(set(harness.firing_alerts()) - expected_set)
        harness.clear()
        rows_list.append(
            {
                "fault_id": fault_id,
                "expected_alerts": sorted(expected_set),
                "fired_after_seconds": fired_at_dict,
                "all_fired": set(fired_at_dict) == expected_set,
                "other_alerts_firing": unexpected_list,
                "checked_at": datetime.now(UTC).isoformat(),
            }
        )
        print(rows_list[-1])

    write_results(
        f"sandbox_fault_alerts_{args.backend}",
        {
            "faults_checked": len(rows_list),
            "faults_with_all_alerts": sum(1 for row in rows_list if row["all_fired"]),
        },
        "eval/live.yaml",
        extra={"faults": rows_list},
    )
