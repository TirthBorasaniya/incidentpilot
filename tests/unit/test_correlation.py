"""Tests for alert correlation: hop distance, the join rule, and offline grouping."""

from datetime import UTC, datetime, timedelta

import pytest

from incidentpilot.graph.correlation import (
    IncidentGroup,
    build_topology,
    group_accepts,
    group_alerts,
    hop_distance,
    load_topology,
    plan_incidents,
    services_related,
)

pytestmark = pytest.mark.unit

START = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def alert(name: str, service: str) -> dict:
    return {"labels": {"alertname": name, "service": service}, "fingerprint": f"fp-{name}"}


@pytest.fixture
def topology():
    return load_topology()


# ============= Hop distance =============


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        ("model-server", "model-server", 0),
        ("model-server", "redis", 1),
        ("redis", "model-server", 1),
        ("feature-worker", "model-server", 2),
        ("retrain-job", "model-server", 1),
        ("retrain-job", "feature-worker", 3),
        ("retrain-job", "redis", 2),
        ("drift-monitor", "model-server", None),
        ("drift-monitor", "drift-monitor", 0),
        ("model-server", "unknown-service", None),
        ("", "model-server", None),
    ],
)
def test_hop_distance_over_the_declared_topology(topology, source, target, expected):
    """Distances ignore edge direction; undeclared or empty services have none."""
    assert hop_distance(topology, source, target) == expected


def test_relatedness_follows_max_hops():
    """Two hops relate by default; one hop does not relate a two-hop pair."""
    config = {
        "group_window_seconds": 120,
        "max_hops": 1,
        "dispatch_hold_seconds": 0,
        "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}],
    }
    topology = build_topology(config)
    assert services_related(topology, "a", "b")
    assert not services_related(topology, "a", "c")
    assert services_related(build_topology({**config, "max_hops": 2}), "a", "c")


# ============= Join rule =============


def test_join_requires_the_window_and_a_nearby_service(topology):
    """The window edge is inclusive; one second later, or before the first alert, fails."""
    group = IncidentGroup("inc-1", START, {"model-server"})

    assert group_accepts(group, "redis", START + timedelta(seconds=120), topology)
    assert not group_accepts(group, "redis", START + timedelta(seconds=121), topology)
    assert not group_accepts(group, "redis", START - timedelta(seconds=1), topology)
    assert not group_accepts(group, "drift-monitor", START + timedelta(seconds=5), topology)
    assert not group_accepts(group, "", START + timedelta(seconds=5), topology)


def test_plan_attaches_to_an_open_incident_or_opens_a_new_one(topology):
    """A related alert joins the open incident; an unrelated one opens its own."""
    open_incidents_list = [
        {
            "id": "inc-1",
            "first_alert_at": (START - timedelta(seconds=30)).isoformat(),
            "services": ["model-server"],
        }
    ]
    groups = plan_incidents(
        open_incidents_list,
        [alert("ServiceDown", "redis"), alert("DriftMonitorStale", "drift-monitor")],
        START,
        topology,
    )

    assert [group.incident_id for group in groups] == ["inc-1", None]
    assert groups[0].alerts_list[0]["labels"]["alertname"] == "ServiceDown"
    assert groups[0].services_set == {"model-server", "redis"}
    assert groups[1].services_set == {"drift-monitor"}


def test_alerts_of_one_payload_group_with_each_other(topology):
    """Without an open incident, related alerts of one payload share a new incident."""
    groups = plan_incidents(
        [],
        [alert("ServiceDown", "redis"), alert("ServingErrorRateHigh", "model-server")],
        START,
        topology,
    )

    assert len(groups) == 1 and groups[0].incident_id is None
    assert len(groups[0].alerts_list) == 2


def test_an_expired_open_incident_is_not_joined(topology):
    """An incident whose first alert is older than the window is not a candidate."""
    stale = [
        {
            "id": "inc-old",
            "first_alert_at": (START - timedelta(seconds=300)).isoformat(),
            "services": ["model-server"],
        }
    ]
    groups = plan_incidents(stale, [alert("ServiceDown", "redis")], START, topology)

    assert [group.incident_id for group in groups] == [None]


def test_the_oldest_matching_incident_wins(topology):
    """When two open incidents qualify, the alert joins the one that opened first."""

    def incident(incident_id: str, age_seconds: int, service: str) -> dict:
        first_alert_at = (START - timedelta(seconds=age_seconds)).isoformat()
        return {"id": incident_id, "first_alert_at": first_alert_at, "services": [service]}

    incidents_list = [incident("newer", 10, "redis"), incident("older", 50, "model-server")]
    groups = plan_incidents(incidents_list, [alert("X", "toxiproxy")], START, topology)

    assert [group.incident_id for group in groups] == ["older"]


# ============= Offline grouping =============


def test_f7_alerts_arriving_separately_form_one_incident(topology):
    """ServiceDown for redis and ServingErrorRateHigh for model-server, 20 s apart, group."""
    timed = [
        (alert("ServingErrorRateHigh", "model-server"), START + timedelta(seconds=20)),
        (alert("ServiceDown", "redis"), START),
    ]
    groups = group_alerts(timed, topology)

    assert len(groups) == 1
    assert [item["labels"]["alertname"] for item in groups[0]] == [
        "ServiceDown",
        "ServingErrorRateHigh",
    ]


def test_a_distractor_on_an_unconnected_service_stays_separate(topology):
    """The drift-monitor staleness alert never joins a serving-path incident."""
    timed = [
        (alert("FeatureStalenessHigh", "feature-worker"), START),
        (alert("DriftMonitorStale", "drift-monitor"), START + timedelta(seconds=15)),
    ]
    assert len(group_alerts(timed, topology)) == 2


def test_grouping_depends_on_arrival_time_not_input_order(topology):
    """The same alerts in a different list order produce the same groups."""
    timed = [
        (alert("ServiceDown", "redis"), START),
        (alert("ServingErrorRateHigh", "model-server"), START + timedelta(seconds=200)),
    ]
    assert len(group_alerts(timed, topology)) == 2
    assert len(group_alerts(list(reversed(timed)), topology)) == 2
