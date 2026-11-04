"""Alert correlation: decides, with deterministic code, which alerts belong to one incident.
An alert joins an open incident when it arrives within the group window of that incident's
first alert and its service is within a few hops of the incident's services in the declared
dependency graph; otherwise it opens a new incident."""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any

from incidentpilot.common.config import load_config

# ============= Topology =============


@dataclass(frozen=True)
class Topology:
    """Undirected dependency graph and the grouping parameters."""

    adjacency_dict: dict[str, frozenset[str]]
    group_window_seconds: float
    max_hops: int
    dispatch_hold_seconds: float


def build_topology(config_dict: dict) -> Topology:
    """
    Build a topology from a parsed config.

    Parameters
    ----------
    config_dict : dict
        Parsed `configs/topology.yaml`.

    Returns
    -------
    topology : Topology
        Graph with each edge usable in both directions.
    """
    neighbors_dict: dict[str, set[str]] = {}
    for edge in config_dict["edges"]:
        neighbors_dict.setdefault(edge["from"], set()).add(edge["to"])
        neighbors_dict.setdefault(edge["to"], set()).add(edge["from"])
    return Topology(
        adjacency_dict={service: frozenset(items) for service, items in neighbors_dict.items()},
        group_window_seconds=float(config_dict["group_window_seconds"]),
        max_hops=int(config_dict["max_hops"]),
        dispatch_hold_seconds=float(config_dict["dispatch_hold_seconds"]),
    )


@lru_cache(maxsize=1)
def load_topology() -> Topology:
    """Return the topology declared in `configs/topology.yaml`."""
    return build_topology(load_config("topology.yaml"))


def hop_distance(topology: Topology, source: str, target: str) -> int | None:
    """
    Shortest number of dependency edges between two services.

    Parameters
    ----------
    topology : Topology
        Dependency graph.
    source : str
        Service name.
    target : str
        Service name.

    Returns
    -------
    distance : int | None
        Zero for the same service, None when either is undeclared or they are disconnected.
    """
    if not source or not target:
        return None
    if source == target:
        return 0
    if source not in topology.adjacency_dict or target not in topology.adjacency_dict:
        return None
    seen_set = {source}
    queue: deque[tuple[str, int]] = deque([(source, 0)])
    while queue:
        service, distance = queue.popleft()
        for neighbor in topology.adjacency_dict[service]:
            if neighbor == target:
                return distance + 1
            if neighbor not in seen_set:
                seen_set.add(neighbor)
                queue.append((neighbor, distance + 1))
    return None


def services_related(topology: Topology, source: str, target: str) -> bool:
    """One-line helper: the services are the same or within `max_hops` of each other."""
    distance = hop_distance(topology, source, target)
    return distance is not None and distance <= topology.max_hops


# ============= Grouping =============


@dataclass
class IncidentGroup:
    """
    An incident candidate: an existing open incident, or a new one opened by this planning.

    `incident_id` is None for a new incident. `alerts_list` holds only the alerts added
    during planning.
    """

    incident_id: str | None
    first_alert_at: datetime
    services_set: set[str]
    alerts_list: list[dict] = field(default_factory=list)


def alert_service(alert: dict) -> str:
    """One-line helper reading the `service` label of an Alertmanager alert dict."""
    return (alert.get("labels") or {}).get("service", "")


def group_accepts(
    group: IncidentGroup, service: str, received_at: datetime, topology: Topology
) -> bool:
    """
    Decide whether an alert joins a group.

    Parameters
    ----------
    group : IncidentGroup
        Candidate incident.
    service : str
        Service of the arriving alert.
    received_at : datetime
        Arrival time of the alert.
    topology : Topology
        Dependency graph and parameters.

    Returns
    -------
    accepts : bool
        True when the alert arrives within the window after the group's first alert and its
        service is within `max_hops` of any service already in the group.
    """
    elapsed = (received_at - group.first_alert_at).total_seconds()
    if elapsed < 0 or elapsed > topology.group_window_seconds:
        return False
    return any(services_related(topology, service, other) for other in group.services_set)


def assign_alert(
    groups_list: list[IncidentGroup], alert: dict, received_at: datetime, topology: Topology
) -> IncidentGroup:
    """
    Add an alert to the first group that accepts it, or open a new group.

    Parameters
    ----------
    groups_list : list[IncidentGroup]
        Candidates in order of first alert; a new group is appended when none accepts.
    alert : dict
        Alertmanager alert with a `labels` dict.
    received_at : datetime
        Arrival time.
    topology : Topology
        Dependency graph and parameters.

    Returns
    -------
    group : IncidentGroup
        The group the alert now belongs to.
    """
    service = alert_service(alert)
    for group in groups_list:
        if group_accepts(group, service, received_at, topology):
            group.alerts_list.append(alert)
            group.services_set.add(service)
            return group
    group = IncidentGroup(None, received_at, {service}, [alert])
    groups_list.append(group)
    return group


def plan_incidents(
    open_incidents_list: list[dict], alerts_list: list[dict], now: datetime, topology: Topology
) -> list[IncidentGroup]:
    """
    Decide, for alerts arriving together, which open incident each joins and which open new
    incidents.

    Parameters
    ----------
    open_incidents_list : list[dict]
        Open incident records with `id`, `first_alert_at` (ISO) and `services` (list).
    alerts_list : list[dict]
        Alertmanager alerts arriving at `now`.
    now : datetime
        Arrival time.
    topology : Topology
        Dependency graph and parameters.

    Returns
    -------
    groups_list : list[IncidentGroup]
        Groups that received at least one alert; `incident_id` is None for new incidents.
    """
    groups_list = [
        IncidentGroup(
            incident["id"],
            datetime.fromisoformat(incident["first_alert_at"]),
            set(incident.get("services") or []),
        )
        for incident in sorted(open_incidents_list, key=lambda item: item["first_alert_at"])
    ]
    for alert in alerts_list:
        assign_alert(groups_list, alert, now, topology)
    return [group for group in groups_list if group.alerts_list]


def group_alerts(
    timed_alerts_list: list[tuple[dict, datetime]], topology: Topology
) -> list[list[dict]]:
    """
    Replay the grouping offline over alerts with their own arrival times.

    Parameters
    ----------
    timed_alerts_list : list[tuple[dict, datetime]]
        Alertmanager alerts with arrival times, in any order.
    topology : Topology
        Dependency graph and parameters.

    Returns
    -------
    groups_list : list[list[dict]]
        Alerts of each incident the live rule would have opened, in arrival order.
    """
    groups_list: list[IncidentGroup] = []
    for alert, received_at in sorted(timed_alerts_list, key=lambda item: item[1]):
        assign_alert(groups_list, alert, received_at, topology)
    return [group.alerts_list for group in groups_list]


def open_incidents(incidents_list: list[dict], closed_statuses: Any) -> list[dict]:
    """One-line helper keeping incidents whose status is not closed."""
    return [
        incident for incident in incidents_list if incident.get("status") not in closed_statuses
    ]
