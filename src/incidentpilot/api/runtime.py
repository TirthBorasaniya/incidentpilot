"""Long-lived application runtime: tracer, LLM cache, checkpointed graph, Slack notifier,
executor client, approval service, and the functions that run incidents."""

import logging
import sqlite3
import time

from langgraph.checkpoint.sqlite import SqliteSaver
from slack_sdk import WebClient

from incidentpilot.api.models import AlertModel
from incidentpilot.common.audit import update_incident_fields, webhook_alerts_for_incident
from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.settings import Settings, get_settings, secret_value
from incidentpilot.common.tracing import LangfuseCallbackAdapter, Tracer
from incidentpilot.graph.approvals import ApprovalService
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.graph.legacy import run_legacy_graph
from incidentpilot.graph.runtime import build_live_deps
from incidentpilot.tools.context import default_tool_context, use_tool_context
from incidentpilot.tools.executor_client import ExecutorClient
from incidentpilot.tools.slack import SlackNotifier

logger = logging.getLogger(__name__)


class AppRuntime:
    """Objects shared across requests and background incident runs."""

    def __init__(self, settings: Settings | None = None):
        """
        Build every shared component from settings.

        Parameters
        ----------
        settings : Settings | None
            Settings; read from the environment when None.
        """
        self.settings = settings or get_settings()
        self.tracer = Tracer(
            self.settings.langfuse_public_key,
            secret_value(self.settings.langfuse_secret_key),
            self.settings.langfuse_host,
        )
        self.llm_cache = DiskCache(self.settings.llm_cache_dir)
        self.settings.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.checkpointer = SqliteSaver(
            sqlite3.connect(self.settings.checkpoint_db_path, check_same_thread=False)
        )
        self.graph = build_graph(checkpointer=self.checkpointer)
        bot_token = secret_value(self.settings.slack_bot_token)
        self.notifier = (
            SlackNotifier(
                WebClient(token=bot_token),
                self.settings.slack_channel,
                self.settings.slack_oncall_group_id,
            )
            if bot_token
            else None
        )
        self.executor = ExecutorClient(
            self.settings.executor_url, secret_value(self.settings.executor_token) or ""
        )
        self.approvals = ApprovalService(self.graph, self.deps_for, db_path=self.settings.db_path)

    def deps_for(self, incident_id: str) -> GraphDeps:
        """Fresh dependencies for one incident; the LLM client is per incident."""
        return build_live_deps(
            self.settings,
            self.llm_cache,
            trace=self.tracer.trace("incident", incident_id),
            notifier=self.notifier,
            executor=self.executor,
        )

    def run_incident(
        self, incident_id: str, alerts_raw_list: list[dict], hold_seconds: float = 0.0
    ) -> None:
        """
        Run the evidence-first graph until it closes or pauses for approval.

        Parameters
        ----------
        incident_id : str
            Incident id, also the LangGraph thread id.
        alerts_raw_list : list[dict]
            Alerts of the group when the incident opened, each with `received_at`.
        hold_seconds : float
            Time to wait before starting, after which the group is re-read from the webhook
            log so alerts that joined the incident meanwhile are investigated with it.
        """
        if hold_seconds > 0:
            time.sleep(hold_seconds)
            alerts_raw_list = (
                webhook_alerts_for_incident(incident_id, db_path=self.settings.db_path)
                or alerts_raw_list
            )
        deps = self.deps_for(incident_id)
        started_monotonic = time.monotonic()
        try:
            with use_tool_context(deps.tool_context):
                self.graph.invoke(
                    {"incident_id": incident_id, "alerts_raw": alerts_raw_list},
                    config={"configurable": {"thread_id": incident_id, "deps": deps}},
                )
        # a background task has no caller to propagate to, so record the failure on the incident
        except Exception as error:  # noqa: BLE001
            logger.exception("agent run failed", extra={"incident_id": incident_id})
            update_incident_fields(incident_id, status="failed", metrics_json={"error": str(error)})
            return
        finally:
            self.tracer.flush()
        update_incident_fields(
            incident_id,
            metrics_json={
                "duration_seconds": time.monotonic() - started_monotonic,
                "llm_stats": vars(deps.llm_client.stats).copy(),
            },
        )

    def run_legacy(self, incident_id: str, alert: AlertModel) -> None:
        """
        Run the original graph for one alert (baseline profile).

        Parameters
        ----------
        incident_id : str
            Incident id.
        alert : AlertModel
            First alert of the payload.
        """
        trace = self.tracer.trace("incident-legacy", incident_id)
        llm_client = LLMClient(
            secret_value(self.settings.groq_api_key),
            self.llm_cache,
            o_offline=self.settings.o_llm_offline,
        )
        started_monotonic = time.monotonic()
        try:
            with use_tool_context(default_tool_context()):
                final_state = run_legacy_graph(
                    incident_id,
                    alert.labels,
                    alert.annotations,
                    llm_client,
                    self.settings.groq_model,
                    callbacks_list=[LangfuseCallbackAdapter(trace)],
                )
        # a background task has no caller to propagate to, so record the failure on the incident
        except Exception as error:  # noqa: BLE001
            logger.exception("agent run failed", extra={"incident_id": incident_id})
            update_incident_fields(incident_id, status="failed", metrics_json={"error": str(error)})
            return
        finally:
            self.tracer.flush()
        update_incident_fields(
            incident_id,
            metrics_json={
                "model": self.settings.groq_model,
                "duration_seconds": time.monotonic() - started_monotonic,
                "malformed_count": final_state.get("malformed_count", 0),
                "llm_stats": vars(llm_client.stats).copy(),
            },
        )
