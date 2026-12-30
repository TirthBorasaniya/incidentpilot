"""Per-run tool context: backend endpoints, the pinned evaluation time used for replay, the
active defense layers, and a record of every tool call."""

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
    `sent_messages_list` collects what an evaluation run would have posted to Slack.
    """

    prometheus_url: str
    log_reader: Any
    profile: str = "sandbox"
    eval_ts: datetime | None = None
    defenses: DefenseConfig = field(default_factory=DefenseConfig)
    o_dry_run: bool = False
    prometheus_http: Any = None
    sent_messages_list: list[dict] = field(default_factory=list)
    events_list: list[dict] = field(default_factory=list)

    def now(self) -> datetime:
        """Return the pinned evaluation time, or the current UTC time when not pinned."""
        return self.eval_ts if self.eval_ts is not None else datetime.now(UTC)

    def record(self, tool: str, arguments: dict, outcome: dict) -> None:
        """Append one tool call to the run's event list."""
        self.events_list.append({"tool": tool, "arguments": arguments, **outcome})


def default_tool_context() -> ToolContext:
    """Build a live tool context from settings."""
    from incidentpilot.tools.logs import build_log_reader

    settings = get_settings()
    return ToolContext(
        prometheus_url=settings.prometheus_url,
        log_reader=build_log_reader(settings),
        profile=settings.profile,
        defenses=DefenseConfig(
            o_enable_allowlist=settings.o_enable_allowlist,
            o_enable_delimiting=settings.o_enable_delimiting,
            o_enable_boundary_validation=settings.o_enable_boundary_validation,
        ),
    )
