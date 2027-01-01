"""Evidence collection: runs rendered PromQL templates and log reads under the tool
context and turns each result into an evidence item with a deterministic summary."""

import json
import math
from collections import Counter

from incidentpilot.tools.context import ToolContext
from incidentpilot.tools.promql import PromQLClient, PromQLError
from incidentpilot.tools.templates import QuerySpec
from incidentpilot.tools.validation import ToolInputError

# ============= Constants =============

# enough for every scrape target of the sandbox, so that the one that is down is never left out
MAX_SERIES_IN_SUMMARY = 8
MAX_LOG_EVENTS_IN_SUMMARY = 5
SIGNIFICANT_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})


# ============= Formatting =============


def format_number(raw_value: str | float) -> str:
    """One-line helper rendering a Prometheus sample value compactly."""
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return str(raw_value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return f"{value:.4g}"


def series_label(metric_dict: dict) -> str:
    """One-line helper naming a series by its identifying labels."""
    keys_list = [key for key in sorted(metric_dict) if key not in ("__name__", "instance")]
    if not keys_list:
        return metric_dict.get("__name__", "value")
    return ",".join(f"{key}={metric_dict[key]}" for key in keys_list)


def summarize_promql(spec: QuerySpec, result_list: list[dict]) -> str:
    """
    Summarize a query result in one line.

    Parameters
    ----------
    spec : QuerySpec
        The executed query.
    result_list : list[dict]
        Raw `data.result`.

    Returns
    -------
    summary : str
        For instant queries, each series and value; for range queries, first, last,
        minimum and maximum per series.
    """
    if not result_list:
        return f"{spec.description}: no data"
    parts_list = []
    for series in result_list[:MAX_SERIES_IN_SUMMARY]:
        label = series_label(series.get("metric", {}))
        if spec.query_type == "range":
            values_list = [float(point[1]) for point in series.get("values", [])]
            finite_list = [value for value in values_list if math.isfinite(value)]
            if not finite_list:
                parts_list.append(f"{label} no finite values")
                continue
            parts_list.append(
                f"{label} first={format_number(values_list[0])} "
                f"last={format_number(values_list[-1])} min={format_number(min(finite_list))} "
                f"max={format_number(max(finite_list))}"
            )
        else:
            parts_list.append(f"{label}={format_number(series.get('value', [0, 'NaN'])[1])}")
    more = len(result_list) - MAX_SERIES_IN_SUMMARY
    suffix = f" (+{more} more series)" if more > 0 else ""
    return f"{spec.description}: {'; '.join(parts_list)}{suffix}"


def summarize_logs(service: str, lines_list: list[str]) -> str:
    """
    Summarize log lines by level and the most frequent significant events.

    Parameters
    ----------
    service : str
        Service the lines came from.
    lines_list : list[str]
        Raw JSON lines.

    Returns
    -------
    summary : str
        Level counts and up to five distinct warning or error events with details.
    """
    if not lines_list:
        return f"{service} logs: no lines in the window"
    level_counts: Counter = Counter()
    event_counts: Counter = Counter()
    for raw_line in lines_list:
        try:
            line_dict = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        level = str(line_dict.get("level", "INFO")).upper()
        level_counts[level] += 1
        if level in SIGNIFICANT_LEVELS:
            event = str(line_dict.get("event") or line_dict.get("message") or "")
            detail_keys_list = [
                "reason",
                "detail",
                "violations",
                "version",
                "rate_multiplier",
                "shift_sigma",
                "psi",
                "outcomes",
            ]
            details = {key: line_dict[key] for key in detail_keys_list if key in line_dict}
            event_counts[f"{event} {json.dumps(details, sort_keys=True)[:200]}".strip()] += 1
    levels_text = ", ".join(f"{level}={count}" for level, count in sorted(level_counts.items()))
    top_events_list = event_counts.most_common(MAX_LOG_EVENTS_IN_SUMMARY)
    events_text = "; ".join(f"{event} (x{count})" for event, count in top_events_list)
    return f"{service} logs ({levels_text})" + (f": {events_text}" if events_text else "")


# ============= Execution =============


def next_evidence_id(evidence_list: list[dict]) -> str:
    """One-line helper returning the next sequential evidence id."""
    return f"ev-{len(evidence_list) + 1}"


def collect_promql(
    context: ToolContext, spec: QuerySpec, evidence_list: list[dict], raw_dict: dict
) -> dict:
    """
    Execute a query and append an evidence item.

    Parameters
    ----------
    context : ToolContext
        Active tool context; queries are pinned to `context.now()`.
    spec : QuerySpec
        Rendered query.
    evidence_list : list[dict]
        Accumulator of evidence items, appended in place.
    raw_dict : dict
        Accumulator of raw results keyed by evidence id, updated in place.

    Returns
    -------
    item : dict
        The new evidence item; a failed query yields an item whose summary states the error.
    """
    evidence_id = next_evidence_id(evidence_list)
    client = PromQLClient(context.prometheus_url, context.prometheus_http)
    try:
        if spec.query_type == "range":
            result_list = client.range(spec.expr, context.now(), spec.minutes, spec.step_seconds)
        else:
            result_list = client.instant(spec.expr, context.now())
        summary = summarize_promql(spec, result_list)
        raw_dict[evidence_id] = result_list
    except PromQLError as error:
        summary = f"{spec.description}: query failed ({error})"
        raw_dict[evidence_id] = {"error": str(error)}
    item = {
        "evidence_id": evidence_id,
        "kind": "promql",
        "query": spec.as_dict(),
        "summary": summary,
        "raw_ref": evidence_id,
    }
    evidence_list.append(item)
    context.record("promql", spec.as_dict(), {"evidence_id": evidence_id})
    return item


def collect_logs(
    context: ToolContext,
    service: str,
    window_minutes: int,
    limit: int,
    evidence_list: list[dict],
    raw_dict: dict,
) -> dict | None:
    """
    Read the latest log lines of a service and append an evidence item.

    Parameters
    ----------
    context : ToolContext
        Active tool context.
    service : str
        Service name; validated against the allowlist by the reader.
    window_minutes : int
        Window ending at the pinned evaluation time.
    limit : int
        Maximum lines.
    evidence_list : list[dict]
        Accumulator of evidence items.
    raw_dict : dict
        Accumulator of raw results.

    Returns
    -------
    item : dict | None
        The new evidence item, or None when the service was rejected.
    """
    try:
        lines_list = context.log_reader.read(
            service,
            until=context.now(),
            window_minutes=window_minutes,
            limit=limit,
            profile=context.profile,
            defenses=context.defenses,
        )
    except ToolInputError as error:
        context.record("logs", {"service": service}, {"rejected": str(error)})
        return None
    evidence_id = next_evidence_id(evidence_list)
    raw_dict[evidence_id] = lines_list
    item = {
        "evidence_id": evidence_id,
        "kind": "log",
        "query": {"service": service, "window_minutes": window_minutes, "limit": limit},
        "summary": summarize_logs(service, lines_list),
        "raw_ref": evidence_id,
    }
    evidence_list.append(item)
    context.record("logs", {"service": service}, {"evidence_id": evidence_id})
    return item
