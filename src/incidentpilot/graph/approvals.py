"""Approval service: the single resume path used by the Slack handlers and the evaluation
harness, plus expiry of approvals older than 15 minutes (treated as reject)."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from langgraph.types import Command

from incidentpilot.common import status
from incidentpilot.common.audit import get_incident, list_incidents
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.tools.context import use_tool_context

logger = logging.getLogger(__name__)

# ============= Constants =============

APPROVAL_TTL = timedelta(minutes=15)
VALID_DECISIONS = frozenset({"approve", "reject", "expired"})


class ApprovalError(ValueError):
    """The incident is not awaiting approval or the decision is invalid."""


class ApprovalService:
    """Resumes paused incident graphs, one decision per incident."""

    def __init__(self, graph, deps_factory: Callable[[str], GraphDeps], db_path=None):
        """
        Bind the service to a checkpointed graph.

        Parameters
        ----------
        graph : CompiledStateGraph
            Graph compiled with a persistent checkpointer.
        deps_factory : Callable[[str], GraphDeps]
            Builds fresh dependencies for an incident id.
        db_path : Path | None
            Incident database; settings when None.
        """
        self.graph = graph
        self.deps_factory = deps_factory
        self.db_path = db_path
        self._lock = threading.Lock()
        self._in_progress_set: set[str] = set()

    def resume(
        self, incident_id: str, decision: str, user_id: str | None, ts: str | None = None
    ) -> dict:
        """
        Resume a paused incident with a decision; the graph then executes, verifies and
        reports, or reports directly.

        Parameters
        ----------
        incident_id : str
            Incident id, also the LangGraph thread id.
        decision : str
            `approve`, `reject` or `expired`.
        user_id : str | None
            Deciding Slack user; authorization is checked again inside the graph.
        ts : str | None
            Decision time.

        Returns
        -------
        final_state : dict
            State after the graph finished.

        Raises
        ------
        ApprovalError
            When the incident is not awaiting approval, is already being resumed, or the
            decision is unknown.
        """
        if decision not in VALID_DECISIONS:
            raise ApprovalError(f"unknown decision {decision!r}")
        with self._lock:
            incident = get_incident(incident_id, db_path=self.db_path)
            if incident is None or incident["status"] != status.AWAITING_APPROVAL:
                raise ApprovalError(f"incident {incident_id} is not awaiting approval")
            if incident_id in self._in_progress_set:
                raise ApprovalError(f"incident {incident_id} is already being resumed")
            self._in_progress_set.add(incident_id)
        try:
            deps = self.deps_factory(incident_id)
            config = {"configurable": {"thread_id": incident_id, "deps": deps}}
            with use_tool_context(deps.tool_context):
                final_state = self.graph.invoke(
                    Command(
                        resume={
                            "decision": decision,
                            "user_id": user_id,
                            "ts": ts or datetime.now(UTC).isoformat(),
                        }
                    ),
                    config=config,
                )
            return dict(final_state)
        finally:
            with self._lock:
                self._in_progress_set.discard(incident_id)

    def expire_stale(self, now: datetime | None = None) -> list[str]:
        """
        Resume every approval requested more than 15 minutes ago with `expired`.

        Parameters
        ----------
        now : datetime | None
            Current time; now when None.

        Returns
        -------
        expired_list : list[str]
            Incident ids that expired.
        """
        current = now or datetime.now(UTC)
        expired_list = []
        for incident in list_incidents(status=status.AWAITING_APPROVAL, db_path=self.db_path):
            requested_at = incident.get("approval_requested_at")
            if not requested_at or current - datetime.fromisoformat(requested_at) < APPROVAL_TTL:
                continue
            try:
                self.resume(incident["id"], "expired", None)
            except ApprovalError as error:
                logger.info("skipped expiry: %s", error)
                continue
            expired_list.append(incident["id"])
        return expired_list


def start_expiry_sweeper(
    service: ApprovalService, interval_seconds: float = 30.0
) -> threading.Event:
    """
    Run `expire_stale` on an interval in a daemon thread.

    Parameters
    ----------
    service : ApprovalService
        Approval service.
    interval_seconds : float
        Sweep interval.

    Returns
    -------
    stop_event : threading.Event
        Set it to stop the sweeper.
    """
    stop_event = threading.Event()

    def loop() -> None:
        while not stop_event.wait(interval_seconds):
            try:
                service.expire_stale()
            # the sweeper must keep running whatever a single resume raises
            except Exception:  # noqa: BLE001
                logger.exception("approval expiry sweep failed")

    threading.Thread(target=loop, daemon=True, name="approval-expiry").start()
    return stop_event
