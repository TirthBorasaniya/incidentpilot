"""Runtime dependencies of the incident graph, passed through the run config so the
checkpointed state stays plain JSON."""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig

from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.tracing import NullObservation
from incidentpilot.retrieval.runbooks import Runbook
from incidentpilot.tools.context import ToolContext


@dataclass
class GraphDeps:
    """
    Everything nodes use besides state.

    `retriever` provides `search_runbooks(text, k)` and `search_memory(text, k)`.
    `notifier` provides the Slack calls of `tools.slack.SlackNotifier`; None skips Slack.
    `executor` provides `execute(incident_id, action, params, approver, o_dry_run)`.
    `memory_writer(incident_id, memory_dict)` stores incident memory; None skips it.
    `postmortem_dir` is where `report` writes the postmortem, or None to skip it;
    `postmortem_end_ts` is the instant until which impact is measured (now when None).
    """

    llm_client: LLMClient
    retriever: Any
    tool_context: ToolContext
    runbook_dict: dict[str, Runbook]
    model_override: str | None = None
    notifier: Any = None
    executor: Any = None
    memory_writer: Any = None
    db_path: Path | None = None
    o_persist: bool = True
    trace: Any = field(default_factory=NullObservation)
    approver_ids: frozenset[str] = frozenset()
    verify_poll_seconds: float = 15.0
    verify_timeout_seconds: float = 600.0
    postmortem_dir: Path | None = None
    o_postmortem: bool = True
    postmortem_end_ts: datetime | None = None


def graph_deps(config: RunnableConfig) -> GraphDeps:
    """One-line helper reading the dependencies from a run config."""
    return (config.get("configurable") or {})["deps"]
