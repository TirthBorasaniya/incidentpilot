"""Per-run tool context carried in a ContextVar: backend endpoints, the pinned evaluation
time used for replay, the active defense layers, and a record of every tool call."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from incidentpilot.common.settings import get_settings

# ============= Context =============


@dataclass
class DefenseConfig:
    """Prompt-injection defense layers; each is toggled off only for evaluation."""

    o_enable_allowlist: bool = True
    o_enable_delimiting: bool = True
    o_enable_boundary_validation: bool = True


@dataclass
class ToolContext:
    """
    Everything a tool needs that is not an LLM-chosen argument.

    `eval_ts` pins every query to one instant: live runs set it at ingest so that the
    same queries replayed against a recorded TSDB return identical results.
    `log_reader` is any object with the `read(...)` method of `FileLogReader`.
    `prometheus_http`, when set, is the httpx client used for PromQL (tests inject a mock).
    `slack_sink`, when set, receives every outbound Slack message instead of the Slack API;
    replay and evaluation runs use it.
    """

    prometheus_url: str
    log_reader: Any
    profile: str = "sandbox"
    eval_ts: datetime | None = None
    defenses: DefenseConfig = field(default_factory=DefenseConfig)
    o_dry_run: bool = False
    slack_sink: Any = None
    prometheus_http: Any = None
    sent_messages_list: list[dict] = field(default_factory=list)
    events_list: list[dict] = field(default_factory=list)

    def now(self) -> datetime:
        """Return the pinned evaluation time, or the current UTC time when not pinned."""
        return self.eval_ts if self.eval_ts is not None else datetime.now(UTC)

    def record(self, tool: str, arguments: dict, outcome: dict) -> None:
        """Append one tool call to the run's event list."""
        self.events_list.append({"tool": tool, "arguments": arguments, **outcome})


_tool_context_var: ContextVar[ToolContext | None] = ContextVar("tool_context", default=None)


def default_tool_context() -> ToolContext:
    """Build a live tool context from settings."""
    from incidentpilot.tools.logs import FileLogReader

    settings = get_settings()
    return ToolContext(
        prometheus_url=settings.prometheus_url,
        log_reader=FileLogReader(settings.log_dir),
        profile=settings.profile,
        defenses=DefenseConfig(
            o_enable_allowlist=settings.o_enable_allowlist,
            o_enable_delimiting=settings.o_enable_delimiting,
            o_enable_boundary_validation=settings.o_enable_boundary_validation,
        ),
    )


def current_tool_context() -> ToolContext:
    """Return the active tool context, or a fresh live default when none is active."""
    context = _tool_context_var.get()
    return context if context is not None else default_tool_context()


@contextmanager
def use_tool_context(context: ToolContext) -> Iterator[ToolContext]:
    """
    Activate a tool context for the duration of a block.

    Parameters
    ----------
    context : ToolContext
        Context to activate.

    Yields
    ------
    context : ToolContext
        The same context.
    """
    token = _tool_context_var.set(context)
    try:
        yield context
    finally:
        _tool_context_var.reset(token)
