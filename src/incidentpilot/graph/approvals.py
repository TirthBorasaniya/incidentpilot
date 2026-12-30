"""Approval service: the single resume path used by the Slack handlers and the evaluation
harness, expiry of approvals older than 15 minutes (treated as reject), and the completion of
runs that a crash interrupted after their approval."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from langgraph.types import Command

from incidentpilot.common import status
from incidentpilot.common.audit import (
    finish_action,
    get_incident,
    list_incidents,
    reserve_action,
    write_audit,
)
from incidentpilot.common.status import APPROVAL_TTL
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.tools.context import use_tool_context

logger = logging.getLogger(__name__)

# ============= Constants =============

VALID_DECISIONS = frozenset({"approve", "reject", "expired"})
WAITING_NODE = "request_approval"
# an execution lasts at most 4 minutes and a verification 10, so a run that has not moved for
# this long has no process behind it
INTERRUPTED_AFTER = timedelta(minutes=15)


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

    # ============= Graph access =============

    def _snapshot(self, incident_id: str):
        """One-line helper returning the stored graph state of an incident."""
        return self.graph.get_state({"configurable": {"thread_id": incident_id}})

    def _invoke(self, incident_id: str, graph_input) -> dict:
        """
        Run the graph of an incident with fresh dependencies until it stops. Every step is
        stored before the next one starts: by default LangGraph stores it in the background,
        and a crash during the action could then lose the approval that led to it.
        """
        deps = self.deps_factory(incident_id)
        with use_tool_context(deps.tool_context):
            final_state = self.graph.invoke(
                graph_input,
                config={"configurable": {"thread_id": incident_id, "deps": deps}},
                durability="sync",
            )
        return dict(final_state)

    # ============= Decisions =============

    def resume(
        self, incident_id: str, decision: str, user_id: str | None, ts: str | None = None
    ) -> dict:
        """
        Resume a paused incident with a decision; the graph then executes, verifies and
        reports, or reports directly. A decision reaches the graph only while it waits for
        one, because LangGraph would otherwise re-run the node a crash interrupted.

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
            refusal = self._refusal(incident_id)
            if refusal is None:
                self._in_progress_set.add(incident_id)
        if refusal is not None:
            raise ApprovalError(self.late_decision(incident_id, decision, user_id) or refusal)
        try:
            return self._invoke(
                incident_id,
                Command(
                    resume={
                        "decision": decision,
                        "user_id": user_id,
                        "ts": ts or datetime.now(UTC).isoformat(),
                    }
                ),
            )
        finally:
            with self._lock:
                self._in_progress_set.discard(incident_id)

    def _refusal(self, incident_id: str) -> str | None:
        """Reason why an incident cannot take a decision now, or None. Holds the lock."""
        incident = get_incident(incident_id, db_path=self.db_path)
        if incident is None or incident["status"] != status.AWAITING_APPROVAL:
            return f"incident {incident_id} is not awaiting approval"
        if incident_id in self._in_progress_set:
            return f"incident {incident_id} is already being resumed"
        if WAITING_NODE not in self._snapshot(incident_id).next:
            return f"incident {incident_id} was already decided"
        return None

    def late_decision(self, incident_id: str, decision: str, user_id: str | None) -> str | None:
        """
        Handle a person's decision on an incident that no longer waits for one. A reject still
        stops an approved action that has not started: it takes the reservation the executor
        would need. Every late decision is written to the audit log.

        Parameters
        ----------
        incident_id : str
            Incident id.
        decision : str
            `approve` or `reject`.
        user_id : str | None
            Deciding user; None for an expiry, which is ignored here.

        Returns
        -------
        effect : str | None
            What the decision changed or came too late for; None when there is nothing to say.
        """
        incident = get_incident(incident_id, db_path=self.db_path)
        if user_id is None or incident is None:
            return None
        if incident["status"] not in (status.AWAITING_APPROVAL, status.EXECUTING):
            effect = f"incident {incident_id} is {incident['status']}; the decision changes nothing"
        elif decision != "reject":
            effect = f"incident {incident_id} was already decided"
        else:
            effect = self._stop_action(incident_id, user_id)
        write_audit(
            incident_id,
            "late_decision",
            approver=user_id,
            result={"decision": decision, "effect": effect},
            db_path=self.db_path,
        )
        return effect

    def _stop_action(self, incident_id: str, user_id: str) -> str:
        """Take the reservation of an action that has not started, and say what that did."""
        earlier = reserve_action(incident_id, self.db_path)
        if earlier is None:
            effect = f"rejected by {user_id} before the action started"
            result_dict = {"ok": False, "rejected": True, "error": effect}
            finish_action(incident_id, result_dict, self.db_path)
            return effect
        if (earlier["result"] or {}).get("rejected"):
            return f"the action of incident {incident_id} was already rejected"
        return f"the action of incident {incident_id} has already started"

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

    # ============= Interrupted runs =============

    def finish_interrupted(
        self, min_age: timedelta = timedelta(0), now: datetime | None = None
    ) -> list[str]:
        """
        Continue runs that stopped after their approval, from their last stored step. The
        executor refuses an action it has already started, so continuing verifies the system
        and closes the incident without acting twice.

        Parameters
        ----------
        min_age : timedelta
            Leave runs alone whose last stored step is younger than this.
        now : datetime | None
            Current time; now when None.

        Returns
        -------
        finished_list : list[str]
            Incident ids that were continued to their end.
        """
        current = now or datetime.now(UTC)
        finished_list = []
        for status_value in (status.AWAITING_APPROVAL, status.EXECUTING, status.VERIFYING):
            for incident in list_incidents(status=status_value, db_path=self.db_path):
                incident_id = incident["id"]
                with self._lock:
                    snapshot = self._snapshot(incident_id)
                    if (
                        incident_id in self._in_progress_set
                        or not snapshot.next
                        or WAITING_NODE in snapshot.next
                        or current - datetime.fromisoformat(snapshot.created_at) < min_age
                    ):
                        continue
                    self._in_progress_set.add(incident_id)
                try:
                    logger.warning("continuing an interrupted run: %s", incident_id)
                    self._invoke(incident_id, None)
                    finished_list.append(incident_id)
                # one run that cannot be finished must not keep the others from finishing
                except Exception:  # noqa: BLE001
                    logger.exception("could not finish %s", incident_id)
                finally:
                    with self._lock:
                        self._in_progress_set.discard(incident_id)
        return finished_list


# ============= Background checks =============


def start_background_checks(
    service: ApprovalService, interval_seconds: float = 30.0
) -> threading.Event:
    """
    Expire stale approvals and finish interrupted runs in daemon threads. Runs that the last
    process left behind are finished at once; later only those that have not moved for
    `INTERRUPTED_AFTER`. The two checks have their own thread, because finishing a run can
    wait ten minutes for the system to recover.

    Parameters
    ----------
    service : ApprovalService
        Approval service.
    interval_seconds : float
        Time between checks.

    Returns
    -------
    stop_event : threading.Event
        Set it to stop both threads.
    """
    stop_event = threading.Event()

    def attempt(name: str, check: Callable[[], object]) -> None:
        try:
            check()
        # the loops must keep running whatever a single resume raises
        except Exception:  # noqa: BLE001
            logger.exception("%s failed", name)

    def expiry_loop() -> None:
        while not stop_event.wait(interval_seconds):
            attempt("approval expiry", service.expire_stale)

    def interrupted_loop() -> None:
        attempt("finishing interrupted runs", service.finish_interrupted)
        while not stop_event.wait(interval_seconds):
            attempt(
                "finishing interrupted runs",
                lambda: service.finish_interrupted(INTERRUPTED_AFTER),
            )

    threading.Thread(target=expiry_loop, daemon=True, name="approval-expiry").start()
    threading.Thread(target=interrupted_loop, daemon=True, name="interrupted-runs").start()
    return stop_event
