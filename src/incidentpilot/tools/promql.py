"""PromQL access: an HTTP client pinned to an evaluation timestamp, and the legacy
LangChain tool used by the original graph."""

import json
from datetime import datetime, timedelta

import httpx
from langchain_core.tools import tool

from incidentpilot.tools.context import current_tool_context
from incidentpilot.tools.validation import (
    MAX_PROMQL_CHARS,
    MAX_WINDOW_MINUTES,
    MIN_WINDOW_MINUTES,
    ToolInputError,
    validate_int_range,
    validate_text,
)

# ============= Constants =============

REQUEST_TIMEOUT_SECONDS = 10.0


class PromQLError(RuntimeError):
    """Prometheus was unreachable or returned an error or an unexpected shape."""


# ============= Client =============


class PromQLClient:
    """Instant and range queries against the Prometheus HTTP API."""

    def __init__(self, base_url: str, http_client: httpx.Client | None = None):
        """
        Bind the client to a Prometheus base URL.

        Parameters
        ----------
        base_url : str
            For example `http://prometheus:9090`.
        http_client : httpx.Client | None
            Injected client, used by tests with a mock transport.
        """
        self.base_url = base_url.rstrip("/")
        self.http_client = http_client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)

    def _get(self, path: str, params: dict) -> dict:
        """Issue a GET and return the `data` member of a successful response."""
        try:
            response = self.http_client.get(f"{self.base_url}{path}", params=params)
        except httpx.RequestError as error:
            raise PromQLError(f"failed to reach Prometheus: {error}") from error

        try:
            body = response.json()
        except json.JSONDecodeError as error:
            raise PromQLError(f"non-JSON response with status {response.status_code}") from error

        if body.get("status") != "success":
            raise PromQLError(f"query failed: {body.get('errorType')}: {body.get('error')}")
        if "data" not in body or "result" not in body["data"]:
            raise PromQLError("unexpected Prometheus response shape, missing data.result")
        return body["data"]

    def instant(self, expr: str, at: datetime) -> list[dict]:
        """
        Evaluate an instant query.

        Parameters
        ----------
        expr : str
            PromQL expression.
        at : datetime
            Evaluation time (timezone-aware).

        Returns
        -------
        result_list : list[dict]
            Vector samples, each `{"metric": {...}, "value": [ts, "value"]}`.
        """
        data = self._get("/api/v1/query", {"query": expr, "time": f"{at.timestamp():.3f}"})
        return data["result"]

    def range(self, expr: str, end: datetime, minutes: int, step_seconds: int) -> list[dict]:
        """
        Evaluate a range query ending at `end`.

        Parameters
        ----------
        expr : str
            PromQL expression.
        end : datetime
            End of the range (timezone-aware).
        minutes : int
            Length of the range.
        step_seconds : int
            Resolution step.

        Returns
        -------
        result_list : list[dict]
            Matrix series, each `{"metric": {...}, "values": [[ts, "value"], ...]}`.
        """
        start = end - timedelta(minutes=minutes)
        data = self._get(
            "/api/v1/query_range",
            {
                "query": expr,
                "start": f"{start.timestamp():.3f}",
                "end": f"{end.timestamp():.3f}",
                "step": f"{step_seconds}s",
            },
        )
        return data["result"]


# ============= Legacy tool =============


@tool
def query_prometheus(promql: str, lookback_minutes: int = 30) -> str:
    """
    Execute a PromQL instant query against Prometheus.

    Parameters
    ----------
    promql : str
        Valid PromQL expression to evaluate.
    lookback_minutes : int
        How many minutes back to set the query time range. Used for
        range queries only. For instant queries, evaluates at now.

    Returns
    -------
    result : str
        JSON-serialized list of metric result dicts, or an error message.
    """
    context = current_tool_context()

    try:
        promql = validate_text(promql, MAX_PROMQL_CHARS, "promql")
        lookback_minutes = validate_int_range(
            lookback_minutes, MIN_WINDOW_MINUTES, MAX_WINDOW_MINUTES, "lookback_minutes"
        )
    except ToolInputError as error:
        context.record("query_prometheus", {"promql": promql}, {"rejected": str(error)})
        return f"Rejected query_prometheus call: {error}"

    try:
        result_list = PromQLClient(context.prometheus_url, context.prometheus_http).instant(
            promql, context.now()
        )
    except PromQLError as error:
        context.record("query_prometheus", {"promql": promql}, {"error": str(error)})
        return f"Prometheus query failed: {error}"

    rendered = json.dumps(result_list, indent=2)
    context.record("query_prometheus", {"promql": promql}, {"output": rendered})
    return rendered
