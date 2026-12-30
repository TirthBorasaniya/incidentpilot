"""An approved action reaches the system once, whatever happens to the process around it."""

import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from incidentpilot.common import status
from incidentpilot.common.audit import get_incident, init_db, log_incident, read_audit
from incidentpilot.graph.approvals import INTERRUPTED_AFTER, ApprovalError, ApprovalService
from incidentpilot.graph.build import build_graph
from incidentpilot.tools.executor import ActionExecutor
from incidentpilot.tools.slack import SlackNotifier
from tests.unit.crash_driver import KILL_POINTS, KILLED, open_service, operations
from tests.unit.graph_harness import make_deps, raw_alert
from tests.unit.test_approval_flow import APPROVER, FakeBackend, FakeSlackClient
from tests.unit.test_graph import REPLIES

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTART_ONCE = [("restart_service", "feature-worker")]
# the process died before anything was reserved, so the approval still stands
NOT_RESERVED = {"before the approval is stored", "before the action is reserved"}


class DiesAfterTheAction:
    """Runs the first action, then fails before the graph can store that it ran."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        result = self.inner.execute(*args, **kwargs)
        if self.calls == 1:
            raise RuntimeError("the process stopped after the action")
        return result


@pytest.fixture
def pending(tmp_path):
    """An incident that waits for approval, with a backend that records every operation."""
    backend = FakeBackend()
    deps = make_deps(
        tmp_path,
        REPLIES,
        ["feature-pipeline-stalled"],
        notifier=SlackNotifier(FakeSlackClient(), "#incidents", "S-ONCALL"),
        approver_ids=frozenset({APPROVER}),
        verify_poll_seconds=0,
        verify_timeout_seconds=0.05,
    )
    deps.executor = ActionExecutor(backend, db_path=deps.db_path)
    init_db(deps.db_path)
    log_incident("inc-1", "FeatureStalenessHigh", {}, {}, db_path=deps.db_path)
    connection = sqlite3.connect(tmp_path / "checkpoints.db", check_same_thread=False)
    graph = build_graph(checkpointer=SqliteSaver(connection))
    graph.invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert("FeatureStalenessHigh", "model-server")]},
        config={"configurable": {"thread_id": "inc-1", "deps": deps}},
    )
    return graph, deps, backend


def approve_and_die(graph, deps) -> ApprovalService:
    """Approve, let the action run, and fail before the result is stored."""
    deps.executor = DiesAfterTheAction(deps.executor)
    service = ApprovalService(graph, lambda _incident_id: deps, db_path=deps.db_path)
    with pytest.raises(RuntimeError, match="stopped after the action"):
        service.resume("inc-1", "approve", APPROVER)
    return service


# ============= One service =============


def test_an_expiry_after_a_crash_does_not_repeat_the_action(pending):
    graph, deps, backend = pending
    service = approve_and_die(graph, deps)

    service.expire_stale(datetime.now(UTC) + timedelta(minutes=16))

    assert backend.operations_list == RESTART_ONCE


def test_a_reject_after_a_crash_does_not_repeat_the_action(pending):
    graph, deps, backend = pending
    service = approve_and_die(graph, deps)

    with contextlib.suppress(ApprovalError):
        service.resume("inc-1", "reject", APPROVER)

    assert backend.operations_list == RESTART_ONCE


def test_two_processes_that_approve_at_once_act_once(pending):
    graph, deps, backend = pending
    first = ApprovalService(graph, lambda _incident_id: deps, db_path=deps.db_path)
    second = ApprovalService(graph, lambda _incident_id: deps, db_path=deps.db_path)
    inner = deps.executor

    class ApprovedAgainMeanwhile:
        """While the first process acts, the second one receives the same approval."""

        entered = False

        def execute(self, *args, **kwargs):
            if not self.entered:
                self.entered = True
                with contextlib.suppress(ApprovalError):
                    second.resume("inc-1", "approve", APPROVER)
            return inner.execute(*args, **kwargs)

    deps.executor = ApprovedAgainMeanwhile()
    first.resume("inc-1", "approve", APPROVER)

    assert backend.operations_list == RESTART_ONCE


def test_a_run_that_may_still_be_alive_is_left_alone(pending):
    graph, deps, _ = pending
    service = approve_and_die(graph, deps)

    assert service.finish_interrupted(INTERRUPTED_AFTER) == []
    later = datetime.now(UTC) + INTERRUPTED_AFTER + timedelta(seconds=1)
    assert service.finish_interrupted(INTERRUPTED_AFTER, now=later) == ["inc-1"]


def test_an_incident_that_waits_for_a_decision_is_not_continued(pending):
    graph, deps, backend = pending
    service = ApprovalService(graph, lambda _incident_id: deps, db_path=deps.db_path)

    assert service.finish_interrupted() == [] and backend.operations_list == []
    assert get_incident("inc-1", db_path=deps.db_path)["status"] == status.AWAITING_APPROVAL


# ============= Killed processes =============


@pytest.fixture(scope="module")
def killed_runs(tmp_path_factory) -> dict[str, Path]:
    """For each kill point, the files of a process that died there after an approval."""

    def run(kill_point: str) -> tuple[str, Path]:
        directory = tmp_path_factory.mktemp(kill_point.replace(" ", "-"))
        completed = subprocess.run(
            [sys.executable, "-m", "tests.unit.crash_driver", str(directory), kill_point],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == KILLED, (kill_point, completed.stderr[-2000:])
        return kill_point, directory

    with ThreadPoolExecutor(4) as pool:
        return dict(pool.map(run, KILL_POINTS))


@pytest.mark.parametrize("next_event", ["restart", "expiry", "reject", "approve"])
@pytest.mark.parametrize("kill_point", KILL_POINTS)
def test_a_killed_process_never_leads_to_a_second_action(
    killed_runs, tmp_path, kill_point, next_event
):
    directory = tmp_path / "files"
    shutil.copytree(killed_runs[kill_point], directory)
    acted_before = operations(directory)
    service, _, deps = open_service(directory)

    if next_event == "expiry":
        assert service.expire_stale(datetime.now(UTC) + timedelta(minutes=16)) == []
    elif next_event != "restart":
        with pytest.raises(ApprovalError):
            service.resume("inc-1", next_event, APPROVER)
    assert service.finish_interrupted() == ["inc-1"]

    if kill_point in NOT_RESERVED:
        # nothing had started: the fresh approval is carried out once, unless a person objects
        expected_list = [] if next_event == "reject" else ["restart_service feature-worker"]
    else:
        expected_list = acted_before
    assert operations(directory) == expected_list
    assert len(expected_list) <= 1
    assert get_incident("inc-1", db_path=deps.db_path)["status"] in status.CLOSED_STATUSES
    assert service.finish_interrupted() == []


def test_a_late_reject_is_audited_with_its_effect(killed_runs, tmp_path):
    effects_dict = {}
    for kill_point in ("before the action is reserved", "during the action"):
        directory = tmp_path / kill_point.replace(" ", "-")
        shutil.copytree(killed_runs[kill_point], directory)
        service, _, deps = open_service(directory)
        with pytest.raises(ApprovalError):
            service.resume("inc-1", "reject", APPROVER)
        row = next(
            row
            for row in read_audit("inc-1", db_path=deps.db_path)
            if row["event"] == "late_decision"
        )
        effects_dict[kill_point] = row["result"]["effect"]

    assert "before the action started" in effects_dict["before the action is reserved"]
    assert "already started" in effects_dict["during the action"]
