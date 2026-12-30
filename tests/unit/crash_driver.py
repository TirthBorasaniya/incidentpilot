"""Approves an incident in a process that is killed at a chosen point.

`test_action_once.py` starts this module as a separate process and then opens the files it
left behind, as a restarted service would.
"""

import os
import sqlite3
import sys
from pathlib import Path

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver

import incidentpilot.graph.nodes.approval as approval_module
import incidentpilot.tools.executor as executor_module
from incidentpilot.common import status
from incidentpilot.common.audit import init_db, log_incident
from incidentpilot.graph.approvals import ApprovalService
from incidentpilot.graph.build import build_graph
from incidentpilot.tools.executor import ActionExecutor
from incidentpilot.tools.slack import SlackNotifier
from tests.unit.graph_harness import make_deps, raw_alert
from tests.unit.test_approval_flow import APPROVER, FakeSlackClient
from tests.unit.test_graph import REPLIES

KILLED = 9
KILL_POINTS = (
    "before the approval is stored",
    "before the action is reserved",
    "before the action",
    "during the action",
    "before the result is stored",
    "after the result is stored",
    "while verifying",
    "while reporting",
)


class FileBackend:
    """Appends every operation to a file, so that it outlives the process."""

    def __init__(self, path: Path):
        self.path = path

    def restart_service(self, service: str) -> dict:
        with self.path.open("a") as file:
            file.write(f"restart_service {service}\n")
        return {"restarted": [service]}


def operations(directory: Path) -> list[str]:
    """One-line helper returning the operations that reached the system."""
    path = directory / "operations.txt"
    return path.read_text().splitlines() if path.exists() else []


def open_service(directory: Path) -> tuple[ApprovalService, object, object]:
    """Build the service over the files of a directory, as a starting process does."""
    deps = make_deps(
        directory,
        REPLIES,
        ["feature-pipeline-stalled"],
        notifier=SlackNotifier(FakeSlackClient(), "#incidents", "S-ONCALL"),
        approver_ids=frozenset({APPROVER}),
        verify_poll_seconds=0,
        verify_timeout_seconds=0.05,
    )
    init_db(deps.db_path)
    deps.executor = ActionExecutor(FileBackend(directory / "operations.txt"), db_path=deps.db_path)
    connection = sqlite3.connect(directory / "checkpoints.db", check_same_thread=False)
    graph = build_graph(checkpointer=SqliteSaver(connection))
    return ApprovalService(graph, lambda _incident_id: deps, db_path=deps.db_path), graph, deps


def die(*_args, **_kwargs):
    """End the process at once: no exception, no cleanup, no further write."""
    os._exit(KILLED)


def install(kill_point: str, deps) -> None:
    """Make the process die at a kill point."""
    backend, execute = deps.executor.backend, deps.executor.execute
    restart, audit = backend.restart_service, approval_module.audit
    if kill_point == "before the approval is stored":
        approval_module.audit = lambda deps_, incident_id, event, **fields: (
            die() if event == "approval" else audit(deps_, incident_id, event, **fields)
        )
    elif kill_point == "before the action is reserved":
        executor_module.reserve_action = die
    elif kill_point == "before the action":
        backend.restart_service = die
    elif kill_point == "during the action":
        backend.restart_service = lambda service: die(restart(service))
    elif kill_point == "before the result is stored":
        executor_module.finish_action = die
    elif kill_point == "after the result is stored":
        deps.executor.execute = lambda *args, **kwargs: die(execute(*args, **kwargs))
    elif kill_point == "while verifying":
        deps.tool_context.prometheus_http = httpx.Client(transport=httpx.MockTransport(die))
    elif kill_point == "while reporting":
        deps.notifier.post_report = die
    else:
        raise ValueError(f"unknown kill point {kill_point!r}")


if __name__ == "__main__":
    target, point = Path(sys.argv[1]), sys.argv[2]
    service, incident_graph, incident_deps = open_service(target)
    log_incident("inc-1", "FeatureStalenessHigh", {}, {}, db_path=incident_deps.db_path)
    incident_graph.invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert("FeatureStalenessHigh", "model-server")]},
        config={"configurable": {"thread_id": "inc-1", "deps": incident_deps}},
    )
    install(point, incident_deps)
    service.resume("inc-1", "approve", APPROVER)
    raise SystemExit(f"finished with status {status.UNRESOLVED} instead of dying")
