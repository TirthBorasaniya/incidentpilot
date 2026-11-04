"""Tests for the seeded incident plan and the fault manifest format."""

import json
from collections import Counter

import pytest

from incidentpilot.common.settings import CONFIGS_DIR
from incidentpilot.eval.manifest import (
    FaultManifestEntry,
    append_manifest_entry,
    expected_fields_for_fault,
    load_fault_catalog,
    read_manifest,
)
from incidentpilot.eval.plan import build_incident_plan, hash_seed

pytestmark = pytest.mark.unit


def test_plan_is_deterministic():
    """Two builds from the same config are identical."""
    assert build_incident_plan() == build_incident_plan()


def test_committed_plan_matches_the_generator():
    """The committed plan file is exactly what the generator produces, so the split is fixed."""
    committed = json.loads((CONFIGS_DIR / "eval" / "incident_plan.json").read_text())

    assert committed == build_incident_plan()


def test_plan_sizes_match_the_configured_counts():
    """Compose 32 dev and 80 held-out, Kubernetes 40 held-out across F1 to F10."""
    counts = Counter(
        (item["backend"], item["split"]) for item in build_incident_plan()["incidents"]
    )

    assert counts[("compose", "dev")] == 32
    assert counts[("compose", "heldout")] == 80
    assert counts[("kubernetes", "heldout")] == 40


def test_about_a_third_have_distractors():
    """Each backend and split pools distractors to round(n / 3)."""
    incidents = build_incident_plan()["incidents"]
    heldout = [
        item for item in incidents if item["backend"] == "compose" and item["split"] == "heldout"
    ]

    assert sum(1 for item in heldout if item["distractor"]) == 27


def test_dev_and_heldout_ids_are_disjoint():
    """No incident id appears in both splits."""
    incidents = build_incident_plan()["incidents"]
    dev_ids = {item["incident_id"] for item in incidents if item["split"] == "dev"}
    heldout_ids = {item["incident_id"] for item in incidents if item["split"] == "heldout"}

    assert not dev_ids & heldout_ids


def test_drift_incidents_never_get_the_drift_monitor_distractor():
    """F6 cannot carry the DriftMonitorStale distractor, which shares its component."""
    incidents = build_incident_plan()["incidents"]

    assert all(
        item["distractor"]["kind"] != "low_severity_alert"
        for item in incidents
        if item.get("fault_id") == "F6" and item.get("distractor")
    )


def test_hash_seed_is_stable():
    """The derived seed does not depend on the process hash salt."""
    assert hash_seed(1, "a", "b") == hash_seed(1, "a", "b")
    assert hash_seed(1, "a", "b") != hash_seed(1, "b", "a")


def test_catalog_covers_every_fault_row():
    """F1 to F10 are present with an expected runbook and action."""
    faults = load_fault_catalog()["faults"]

    assert sorted(faults, key=lambda key: int(key[1:])) == [f"F{i}" for i in range(1, 11)]
    assert expected_fields_for_fault("F7")["expected_group"] == [
        "ServiceDown",
        "ServingErrorRateHigh",
    ]


def test_manifest_round_trip_with_update(tmp_path):
    """A later line for the same incident replaces the earlier one."""
    path = tmp_path / "faults.jsonl"
    entry = FaultManifestEntry(
        incident_id="i-1",
        fault_id="F3",
        backend="compose",
        split="dev",
        seed=3,
        **expected_fields_for_fault("F3"),
    )
    append_manifest_entry(path, entry)
    append_manifest_entry(path, entry.model_copy(update={"params": {"stop_signal": "SIGKILL"}}))

    entries = read_manifest(path)

    assert len(entries) == 1 and entries[0].params == {"stop_signal": "SIGKILL"}
