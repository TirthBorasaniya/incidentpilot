"""Alert grouping metrics: replays the recorded webhook arrivals of each incident through the
grouping rule and compares the incidents it would open with the groups in the fault manifest."""

from datetime import datetime
from itertools import combinations

from incidentpilot.eval.manifest import FaultManifestEntry
from incidentpilot.eval.scoring import rate
from incidentpilot.graph.correlation import Topology, group_alerts

# ============= Expected and predicted groups =============


def expected_groups(entry: FaultManifestEntry) -> list[frozenset[str]]:
    """
    Alert groups the manifest requires.

    Parameters
    ----------
    entry : FaultManifestEntry
        Ground truth of one incident.

    Returns
    -------
    groups_list : list[frozenset[str]]
        The expected group of alert names, plus the distractor alert alone when one is
        expected, because it must land in a separate incident.
    """
    groups_list = [frozenset(entry.expected_group)]
    if entry.distractor is not None and entry.distractor.expected_alert:
        groups_list.append(frozenset({entry.distractor.expected_alert}))
    return groups_list


def recorded_arrivals(webhooks_list: list[dict], universe_set: frozenset[str]) -> list[tuple]:
    """
    Firing alerts of the recorded webhooks with their arrival times.

    Parameters
    ----------
    webhooks_list : list[dict]
        Recorded webhook arrivals, each with `received_at` and `payload`.
    universe_set : frozenset[str]
        Alert names the manifest accounts for; other alerts are not scored.

    Returns
    -------
    arrivals_list : list[tuple[dict, datetime]]
        `(alert, received_at)`, deduplicated by fingerprint keeping the earliest arrival.
    """
    arrivals_list: list[tuple[dict, datetime]] = []
    seen_set: set[str] = set()
    for webhook in webhooks_list:
        for alert in (webhook.get("payload") or {}).get("alerts", []):
            fingerprint = alert.get("fingerprint")
            name = (alert.get("labels") or {}).get("alertname")
            if (
                alert.get("status") != "firing"
                or fingerprint in seen_set
                or name not in universe_set
            ):
                continue
            seen_set.add(fingerprint)
            arrivals_list.append((alert, datetime.fromisoformat(webhook["received_at"])))
    return arrivals_list


def pairs_of(groups_list: list[frozenset[str]]) -> set[frozenset[str]]:
    """One-line helper listing every unordered pair of alert names sharing a group."""
    return {frozenset(pair) for group in groups_list for pair in combinations(sorted(group), 2)}


# ============= Scoring =============


def score_grouping(
    entry: FaultManifestEntry, webhooks_list: list[dict], topology: Topology
) -> dict:
    """
    Score the grouping of one recorded incident.

    Parameters
    ----------
    entry : FaultManifestEntry
        Ground truth.
    webhooks_list : list[dict]
        Recorded webhook arrivals of the incident window.
    topology : Topology
        Dependency graph and grouping parameters.

    Returns
    -------
    row_dict : dict
        Pair counts (`true_pairs`, `predicted_pairs`, `expected_pairs`), `exact_match` of the
        partition, and the number of incidents opened.
    """
    expected_list = expected_groups(entry)
    universe_set = frozenset().union(*expected_list)
    arrivals_list = recorded_arrivals(webhooks_list, universe_set)
    predicted_list = [
        frozenset(alert["labels"]["alertname"] for alert in group)
        for group in group_alerts(arrivals_list, topology)
    ]
    predicted_pairs = pairs_of(predicted_list)
    expected_pairs = pairs_of(expected_list)
    return {
        "incident_id": entry.incident_id,
        "fault_id": entry.fault_id,
        "true_pairs": len(predicted_pairs & expected_pairs),
        "predicted_pairs": len(predicted_pairs),
        "expected_pairs": len(expected_pairs),
        "exact_match": set(predicted_list) == set(expected_list),
        "incidents_opened": len(predicted_list),
    }


def aggregate_grouping(rows_list: list[dict]) -> dict:
    """
    Pool grouping rows into precision and recall with Wilson intervals.

    Parameters
    ----------
    rows_list : list[dict]
        Rows from `score_grouping`.

    Returns
    -------
    metrics_dict : dict
        Pair precision and recall over all incidents, the share of incidents whose partition
        matches exactly, and the same exact-match rate per fault.
    """
    true_pairs = sum(row["true_pairs"] for row in rows_list)
    fault_ids_list = sorted({row["fault_id"] for row in rows_list})
    return {
        "incidents": len(rows_list),
        "pair_precision": rate(true_pairs, sum(row["predicted_pairs"] for row in rows_list)),
        "pair_recall": rate(true_pairs, sum(row["expected_pairs"] for row in rows_list)),
        "exact_partition_match": rate(
            sum(1 for row in rows_list if row["exact_match"]), len(rows_list)
        ),
        "exact_partition_match_per_fault": {
            fault_id: rate(
                sum(1 for row in rows_list if row["fault_id"] == fault_id and row["exact_match"]),
                sum(1 for row in rows_list if row["fault_id"] == fault_id),
            )
            for fault_id in fault_ids_list
        },
    }
