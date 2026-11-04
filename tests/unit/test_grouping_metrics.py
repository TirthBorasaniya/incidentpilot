"""Tests for grouping precision and recall against the fault manifest."""

import pytest

from incidentpilot.eval.grouping import (
    aggregate_grouping,
    expected_groups,
    recorded_arrivals,
    score_grouping,
)
from incidentpilot.eval.manifest import Distractor, FaultManifestEntry, expected_fields_for_fault
from incidentpilot.graph.correlation import load_topology

pytestmark = pytest.mark.unit


def entry_for(fault_id: str, distractor: Distractor | None = None) -> FaultManifestEntry:
    return FaultManifestEntry(
        incident_id=f"compose-heldout-{fault_id}-00",
        fault_id=fault_id,
        backend="compose",
        split="heldout",
        seed=1,
        distractor=distractor,
        **expected_fields_for_fault(fault_id),
    )


def webhook(name: str, service: str, received_at: str, fingerprint: str | None = None) -> dict:
    return {
        "received_at": received_at,
        "payload": {
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": name, "service": service},
                    "fingerprint": fingerprint or f"fp-{name}",
                }
            ]
        },
    }


F7_WEBHOOKS = [
    webhook("ServiceDown", "redis", "2026-10-01T12:00:00+00:00"),
    webhook("ServingErrorRateHigh", "model-server", "2026-10-01T12:00:25+00:00"),
]


def test_expected_groups_include_the_distractor_alone():
    """The distractor alert must land in its own incident."""
    distractor = Distractor(kind="low_severity_alert", expected_alert="DriftMonitorStale")
    groups = expected_groups(entry_for("F7", distractor))

    assert frozenset({"ServiceDown", "ServingErrorRateHigh"}) in groups
    assert frozenset({"DriftMonitorStale"}) in groups and len(groups) == 2


def test_f7_yields_one_incident_with_two_alerts():
    """Redis down and the serving errors arrive in separate webhooks and group together."""
    row = score_grouping(entry_for("F7"), F7_WEBHOOKS, load_topology())

    assert row["exact_match"] and row["incidents_opened"] == 1
    assert row["true_pairs"] == row["predicted_pairs"] == row["expected_pairs"] == 1


def test_a_split_group_costs_recall_not_precision():
    """Alerts 300 s apart open two incidents: no wrong pair, one missing pair."""
    late = [
        F7_WEBHOOKS[0],
        webhook("ServingErrorRateHigh", "model-server", "2026-10-01T12:05:00+00:00"),
    ]
    row = score_grouping(entry_for("F7"), late, load_topology())

    assert not row["exact_match"] and row["incidents_opened"] == 2
    assert (row["true_pairs"], row["predicted_pairs"], row["expected_pairs"]) == (0, 0, 1)


def test_a_wrongly_merged_distractor_costs_precision():
    """A distractor that lands in the fault's incident adds predicted pairs that are wrong."""
    distractor = Distractor(kind="low_severity_alert", expected_alert="DriftMonitorStale")
    webhooks = [
        webhook("FeatureStalenessHigh", "feature-worker", "2026-10-01T12:00:00+00:00"),
        webhook("DriftMonitorStale", "feature-worker", "2026-10-01T12:00:10+00:00"),
    ]
    row = score_grouping(entry_for("F3", distractor), webhooks, load_topology())

    assert not row["exact_match"]
    assert row["predicted_pairs"] == 1 and row["true_pairs"] == 0 and row["expected_pairs"] == 0


def test_correctly_separated_distractor_is_an_exact_match():
    """The distractor on an unconnected service keeps its own incident."""
    distractor = Distractor(kind="low_severity_alert", expected_alert="DriftMonitorStale")
    webhooks = [
        webhook("FeatureStalenessHigh", "feature-worker", "2026-10-01T12:00:00+00:00"),
        webhook("DriftMonitorStale", "drift-monitor", "2026-10-01T12:00:10+00:00"),
    ]
    row = score_grouping(entry_for("F3", distractor), webhooks, load_topology())

    assert row["exact_match"] and row["incidents_opened"] == 2


def test_unaccounted_alerts_and_repeats_are_ignored():
    """Alerts outside the manifest are not scored; a repeated fingerprint counts once."""
    arrivals = recorded_arrivals(
        [
            *F7_WEBHOOKS,
            webhook("SomethingElse", "redis", "2026-10-01T12:00:05+00:00"),
            webhook("ServiceDown", "redis", "2026-10-01T12:00:40+00:00"),
        ],
        frozenset({"ServiceDown", "ServingErrorRateHigh"}),
    )

    assert [alert["labels"]["alertname"] for alert, _ in arrivals] == [
        "ServiceDown",
        "ServingErrorRateHigh",
    ]


def test_aggregate_pools_pairs_with_wilson_intervals():
    """Precision and recall pool pairs across incidents; exact match is reported per fault."""
    topology = load_topology()
    rows = [
        score_grouping(entry_for("F7"), F7_WEBHOOKS, topology),
        score_grouping(
            entry_for("F7"),
            [
                F7_WEBHOOKS[0],
                webhook("ServingErrorRateHigh", "model-server", "2026-10-01T12:09:00+00:00"),
            ],
            topology,
        ),
    ]
    metrics = aggregate_grouping(rows)

    assert metrics["pair_recall"]["successes"] == 1 and metrics["pair_recall"]["total"] == 2
    assert metrics["pair_precision"]["value"] == 1.0
    assert metrics["exact_partition_match"]["value"] == 0.5
    assert metrics["exact_partition_match_per_fault"]["F7"]["total"] == 2
    low, high = metrics["pair_recall"]["ci95"]
    assert low < 0.5 < high
