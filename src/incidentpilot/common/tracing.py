"""Langfuse tracing through the low-level client, with a LangChain callback adapter for
graphs that still run tools through LangChain."""

import logging
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langfuse import Langfuse

logger = logging.getLogger(__name__)

# ============= Tracer =============


class NullObservation:
    """Stand-in observation used when tracing is disabled, so call sites never branch."""

    def span(self, **kwargs: Any) -> "NullObservation":
        return self

    def generation(self, **kwargs: Any) -> "NullObservation":
        return self

    def update(self, **kwargs: Any) -> "NullObservation":
        return self

    def end(self, **kwargs: Any) -> "NullObservation":
        return self


class Tracer:
    """Thin wrapper over the Langfuse client that degrades to no-ops without credentials."""

    def __init__(self, public_key: str | None, secret_key: str | None, host: str | None):
        """
        Create the Langfuse client when credentials are present.

        Parameters
        ----------
        public_key : str | None
            Langfuse public key.
        secret_key : str | None
            Langfuse secret key.
        host : str | None
            Langfuse host URL.
        """
        self.client: Langfuse | None = None
        if public_key and secret_key:
            self.client = Langfuse(public_key=public_key, secret_key=secret_key, host=host)

    def trace(self, name: str, incident_id: str, metadata: dict | None = None) -> Any:
        """
        Start a trace for one incident run.

        Parameters
        ----------
        name : str
            Trace name.
        incident_id : str
            Incident id, used as the Langfuse session id.
        metadata : dict | None
            Extra metadata attached to the trace.

        Returns
        -------
        trace : StatefulTraceClient | NullObservation
            Trace handle supporting `span`, `generation`, `update`.
        """
        if self.client is None:
            return NullObservation()
        return self.client.trace(name=name, session_id=incident_id, metadata=metadata or {})

    def check_auth(self) -> bool:
        """Report whether the configured credentials are accepted, logging a warning if not."""
        if self.client is None:
            logger.warning("langfuse credentials not configured, tracing disabled")
            return False
        try:
            return bool(self.client.auth_check())
        # the client raises transport and API errors of several unrelated types
        except Exception as error:  # noqa: BLE001
            logger.warning("langfuse auth check failed, traces will not arrive: %s", error)
            return False

    def flush(self) -> None:
        """Flush buffered events to Langfuse."""
        if self.client is not None:
            self.client.flush()


@contextmanager
def traced_span(parent: Any, name: str, span_input: Any = None):
    """
    Open a span under a parent observation and end it on exit, recording errors.

    Parameters
    ----------
    parent : Any
        Trace or span handle.
    name : str
        Span name.
    span_input : Any
        Input recorded on the span.

    Yields
    ------
    span : Any
        The open span handle.
    """
    span = parent.span(name=name, input=span_input)
    try:
        yield span
    except Exception as error:
        span.end(level="ERROR", status_message=str(error))
        raise
    else:
        span.end()


# ============= LangChain adapter =============


class LangfuseCallbackAdapter(BaseCallbackHandler):
    """Forward LangChain tool events to Langfuse spans under one trace."""

    def __init__(self, trace: Any):
        """
        Bind the adapter to a trace.

        Parameters
        ----------
        trace : Any
            Trace handle returned by `Tracer.trace`.
        """
        self.trace = trace
        self.span_dict: dict[UUID, Any] = {}

    def on_tool_start(
        self, serialized: dict[str, Any], input_str: str, *, run_id: UUID, **kwargs: Any
    ) -> None:
        """Open a span for a tool invocation."""
        tool_name = (serialized or {}).get("name", "tool")
        self.span_dict[run_id] = self.trace.span(name=tool_name, input=input_str)

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        """Close the span for a finished tool invocation."""
        span = self.span_dict.pop(run_id, None)
        if span is not None:
            span.end(output=str(output))

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """Close the span for a failed tool invocation."""
        span = self.span_dict.pop(run_id, None)
        if span is not None:
            span.end(level="ERROR", status_message=str(error))
