"""Postmortem generation. The timeline, impact and evidence appendix are built by code from the
audit log, PromQL and the incident state; only the narrative sections come from a model, and
every narrative claim must cite evidence the incident actually retrieved or it is dropped."""

import json
import logging
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from incidentpilot.common.audit import read_audit
from incidentpilot.common.config import repo_relative
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.graph.llm import build_messages, call_node, prompt, render_block
from incidentpilot.graph.nodes.evidence import evidence_payload
from incidentpilot.graph.schemas import Claim, PostmortemNarrative
from incidentpilot.graph.validator import supported_claims
from incidentpilot.tools.promql import PromQLClient, PromQLError
from incidentpilot.tools.templates import templates_config

logger = logging.getLogger(__name__)

# ============= Constants =============

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MAX_DETAIL_CHARS = 160
MAX_TEXT_CHARS = 400
IMPACT_LOOKBACK_SECONDS = 60
FALLBACK_EVIDENCE_CLAIMS = 2
CLAIM_SECTIONS_LIST = ["summary", "root_cause", "detection", "resolution"]
TIMELINE_LINE_PATTERN = re.compile(r"^- (\S+) \| (\S+)(?: \| .*)?$")
CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]+")
POST_CLOSE_EVENTS_SET = frozenset({"postmortem_written", "postmortem_failed"})


# ============= Formatting =============


def utc_text(iso_text: str) -> str:
    """
    Render an ISO time as UTC to the second.

    Parameters
    ----------
    iso_text : str
        ISO 8601 time; a time without an offset is taken as UTC.

    Returns
    -------
    text : str
        For example `2026-10-01T12:00:10Z`.
    """
    moment = datetime.fromisoformat(iso_text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime(UTC_FORMAT)


def sanitize_inline(value: object, max_chars: int = MAX_DETAIL_CHARS) -> str:
    """Collapse control characters and whitespace to single spaces and cap the length."""
    text = " ".join(CONTROL_PATTERN.sub(" ", str(value)).split())
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def format_duration(seconds: float) -> str:
    """One-line helper formatting a duration as minutes and seconds."""
    whole = max(int(seconds), 0)
    return f"{whole // 60}m {whole % 60:02d}s"


# ============= Timeline =============


def describe_row(row: dict) -> str:
    """
    Describe an audit row for the timeline from its action, approver, result and detail.

    Parameters
    ----------
    row : dict
        Audit row as returned by `read_audit`.

    Returns
    -------
    description : str
        Short single-line text; empty when the row carries nothing beyond its event.
    """
    parts_list = []
    if row.get("action"):
        params = f" {json.dumps(row['params'], sort_keys=True)}" if row.get("params") else ""
        parts_list.append(f"action={row['action']}{params}")
    if row.get("approver"):
        parts_list.append(f"approver={row['approver']}")
    for key in ("result", "detail"):
        if row.get(key) not in (None, {}, []):
            parts_list.append(f"{key}={json.dumps(row[key], sort_keys=True, default=str)}")
    return sanitize_inline("; ".join(parts_list))


def render_timeline(audit_rows_list: list[dict]) -> str:
    """
    Render the audit log as a timeline, one line per row in log order.

    Parameters
    ----------
    audit_rows_list : list[dict]
        Audit rows in the order they were written.

    Returns
    -------
    timeline : str
        Lines of the form `- 2026-10-01T12:00:10Z | event | description`.
    """
    lines_list = []
    for row in audit_rows_list:
        line = f"- {utc_text(row['ts'])} | {row['event']}"
        description = describe_row(row)
        lines_list.append(f"{line} | {description}" if description else line)
    return "\n".join(lines_list) if lines_list else "No audit events were recorded."


def parse_timeline(markdown: str) -> list[tuple[str, str]]:
    """
    Read `(time, event)` pairs back from the Timeline section of a postmortem.

    Parameters
    ----------
    markdown : str
        Postmortem text.

    Returns
    -------
    pairs_list : list[tuple[str, str]]
        Pairs in file order; empty when the section is missing.
    """
    match = re.search(r"## Timeline \(UTC\)\n\n(.*?)(?:\n\n## |\Z)", markdown, re.DOTALL)
    if match is None:
        return []
    pairs_list = []
    for line in match.group(1).splitlines():
        line_match = TIMELINE_LINE_PATTERN.match(line)
        if line_match:
            pairs_list.append((line_match.group(1), line_match.group(2)))
    return pairs_list


def section_text(markdown: str, heading: str) -> str:
    """
    Return the body of a `## heading` section.

    Parameters
    ----------
    markdown : str
        Postmortem text.
    heading : str
        Section title without the leading marks.

    Returns
    -------
    text : str
        Section body, empty when the section is missing.
    """
    match = re.search(rf"## {re.escape(heading)}\n\n(.*?)(?:\n\n## |\Z)", markdown, re.DOTALL)
    return match.group(1).strip() if match else ""


def expected_timeline(audit_rows_list: list[dict]) -> list[tuple[str, str]]:
    """
    List the `(time, event)` pairs a postmortem timeline must show.

    Parameters
    ----------
    audit_rows_list : list[dict]
        Audit rows of the incident in log order.

    Returns
    -------
    pairs_list : list[tuple[str, str]]
        Every row written before the postmortem itself, in order.
    """
    return [
        (utc_text(row["ts"]), row["event"])
        for row in audit_rows_list
        if row["event"] not in POST_CLOSE_EVENTS_SET
    ]


# ============= Impact =============


def collect_impact(deps: GraphDeps, state: dict) -> dict:
    """
    Measure the incident's duration, affected services and metric peaks.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies; `postmortem_end_ts` bounds the incident, now when None.
    state : dict
        Final state with validated `alerts`.

    Returns
    -------
    impact_dict : dict
        `alert_duration_seconds`, `services`, `alerts`, `started_at`, `ended_at` and one
        entry per impact template, None when the query returned nothing or failed. The
        Pushgateway profile has no impact metrics.
    """
    alerts_list = state.get("alerts") or []
    started = min(datetime.fromisoformat(alert["received_at"]) for alert in alerts_list)
    ended = deps.postmortem_end_ts or datetime.now(UTC)
    duration = max((ended - started).total_seconds(), 0.0)
    impact_dict: dict = {
        "alert_duration_seconds": int(duration),
        "services": sorted({alert["service"] for alert in alerts_list}),
        "alerts": sorted({alert["alertname"] for alert in alerts_list}),
        "started_at": started.astimezone(UTC).strftime(UTC_FORMAT),
        "ended_at": ended.astimezone(UTC).strftime(UTC_FORMAT),
    }
    if deps.tool_context.profile == "pushgateway":
        return impact_dict
    window = int(duration) + IMPACT_LOOKBACK_SECONDS
    client = PromQLClient(deps.tool_context.prometheus_url, deps.tool_context.prometheus_http)
    for name, spec in templates_config()["impact"].items():
        expr = " ".join(spec["expr"].split()).replace("$WINDOW", str(window))
        try:
            result_list = client.instant(expr, ended)
        except PromQLError as error:
            logger.warning("impact query %s failed: %s", name, error)
            impact_dict[name] = None
            continue
        values_list = [
            float(item["value"][1])
            for item in result_list
            if math.isfinite(float(item["value"][1]))
        ]
        impact_dict[name] = max(values_list) if values_list else None
    return impact_dict


# ============= Narrative =============


def fallback_claims(state: dict, known_ids: set[str]) -> dict[str, list[Claim]]:
    """
    Build summary and root-cause claims from the diagnosis, or from the first evidence items.

    Parameters
    ----------
    state : dict
        Final state.
    known_ids : set[str]
        Evidence ids retrieved in this incident.

    Returns
    -------
    claims_dict : dict[str, list[Claim]]
        `summary` and `root_cause`, each non-empty when any evidence exists.
    """
    diagnosis = state.get("diagnosis") or {}
    diagnosis_claims = supported_claims(
        [Claim(**claim) for claim in diagnosis.get("claims") or []], known_ids
    )
    if diagnosis_claims:
        summary_ids = diagnosis_claims[0].evidence_ids
        summary_text = sanitize_inline(diagnosis.get("summary") or diagnosis_claims[0].text, 400)
        return {
            "summary": [Claim(text=summary_text, evidence_ids=summary_ids)],
            "root_cause": diagnosis_claims,
        }
    items_list = (state.get("evidence_list") or [])[:FALLBACK_EVIDENCE_CLAIMS]
    claims_list = [
        Claim(
            text=sanitize_inline(item["summary"], MAX_TEXT_CHARS),
            evidence_ids=[item["evidence_id"]],
        )
        for item in items_list
    ]
    return {"summary": claims_list, "root_cause": claims_list}


def narrative_messages(deps: GraphDeps, state: dict, impact_dict: dict) -> list[dict]:
    """Assemble the model input: valid ids, evidence, diagnosis, outcome and impact."""
    known_ids = sorted(item["evidence_id"] for item in state["evidence_list"])
    outcome = {
        key: state.get(key)
        for key in ("status", "proposal", "approval", "execution", "verification")
    }
    return build_messages(
        deps,
        prompt("postmortem"),
        [
            ("Valid evidence ids", ", ".join(known_ids)),
            (
                "Evidence",
                render_block(
                    "evidence_data",
                    evidence_payload(state["evidence_list"]),
                    deps.tool_context.defenses.o_enable_delimiting,
                ),
            ),
            ("Diagnosis", json.dumps(state.get("diagnosis"), default=str)),
            ("Outcome", json.dumps(outcome, default=str)),
            ("Impact", json.dumps(impact_dict)),
        ],
        state["alerts"],
    )


def draft_narrative(deps: GraphDeps, state: dict, impact_dict: dict) -> tuple[dict, dict]:
    """
    Generate the narrative sections and drop every claim that cites no valid evidence.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies.
    state : dict
        Final state with at least one evidence item.
    impact_dict : dict
        Output of `collect_impact`.

    Returns
    -------
    narrative_dict : dict
        `summary`, `root_cause`, `detection`, `resolution` as lists of `Claim` and
        `action_items` as strings.
    stats_dict : dict
        `claims_generated`, `claims_valid`, `claims_dropped`, `fallback_sections`.
    """
    known_ids = {item["evidence_id"] for item in state["evidence_list"]}
    parsed, _, _ = call_node(
        deps, state, "postmortem", narrative_messages(deps, state, impact_dict), PostmortemNarrative
    )
    fallback_dict = fallback_claims(state, known_ids)
    narrative_dict: dict = {"detection": [], "resolution": [], "action_items": []}
    stats_dict: dict[str, Any] = {
        "claims_generated": 0,
        "claims_valid": 0,
        "fallback_sections": [],
    }
    for section in CLAIM_SECTIONS_LIST:
        generated_list = list(getattr(parsed, section)) if parsed is not None else []
        kept_list = supported_claims(generated_list, known_ids)
        stats_dict["claims_generated"] += len(generated_list)
        stats_dict["claims_valid"] += len(kept_list)
        if not kept_list and section in fallback_dict:
            kept_list = fallback_dict[section]
            stats_dict["fallback_sections"].append(section)
        narrative_dict[section] = kept_list
    if parsed is not None:
        narrative_dict["action_items"] = [
            sanitize_inline(item, MAX_TEXT_CHARS) for item in parsed.action_items
        ]
    stats_dict["claims_dropped"] = stats_dict["claims_generated"] - stats_dict["claims_valid"]
    return narrative_dict, stats_dict


# ============= Rendering =============


def render_claims(claims_list: list[Claim]) -> list[str]:
    """One-line helper rendering claims as bullets with their cited ids."""
    return [
        f"- {sanitize_inline(claim.text, MAX_TEXT_CHARS)} [{', '.join(claim.evidence_ids)}]"
        for claim in claims_list
    ]


def render_impact(impact_dict: dict) -> list[str]:
    """Render the impact facts as bullets."""

    def peak(name: str, unit: str) -> str:
        value = impact_dict.get(name)
        return f"{value:.3g} {unit}".strip() if value is not None else "no data"

    lines_list = [
        f"- Alert duration: {format_duration(impact_dict['alert_duration_seconds'])} "
        f"({impact_dict['started_at']} to {impact_dict['ended_at']})",
        f"- Affected services: {', '.join(impact_dict['services']) or 'none'}",
        f"- Alerts: {', '.join(impact_dict['alerts'])}",
    ]
    if "latency_p99_peak" in impact_dict:
        lines_list.append(f"- Peak p99 latency: {peak('latency_p99_peak', 's')}")
        lines_list.append(f"- Peak error ratio: {peak('error_ratio_peak', '')}")
    return lines_list


def render_resolution_facts(state: dict) -> list[str]:
    """Render the deterministic outcome facts of the incident."""
    proposal = state.get("proposal") or {}
    approval = state.get("approval") or {}
    execution = state.get("execution") or {}
    verification = state.get("verification") or {}
    lines_list = [f"- Closing status: {state.get('status')}"]
    if proposal:
        params = json.dumps(proposal.get("params") or {}, sort_keys=True)
        lines_list.append(f"- Proposed action: {proposal.get('action')} {params}")
    if approval:
        lines_list.append(f"- Approval decision: {approval.get('decision')}")
    if execution:
        lines_list.append(f"- Execution: ok={execution.get('ok')}")
    if verification:
        lines_list.append(
            f"- Verification: recovered={verification.get('recovered')} "
            f"after {verification.get('polls')} polls"
        )
    return lines_list


def render_evidence_appendix(evidence_list: list[dict]) -> list[str]:
    """Render every evidence item with its kind, query and summary."""
    lines_list = []
    for item in evidence_list:
        query = sanitize_inline(json.dumps(item.get("query"), sort_keys=True), MAX_DETAIL_CHARS)
        lines_list.append(
            f"- {item['evidence_id']} ({item['kind']}): "
            f"{sanitize_inline(item['summary'], MAX_TEXT_CHARS)} (query: `{query}`)"
        )
    return lines_list


def render_postmortem(state: dict, impact_dict: dict, narrative_dict: dict, timeline: str) -> str:
    """
    Assemble the postmortem markdown.

    Parameters
    ----------
    state : dict
        Final state with `status`.
    impact_dict : dict
        Output of `collect_impact`.
    narrative_dict : dict
        Output of `draft_narrative`.
    timeline : str
        Output of `render_timeline`.

    Returns
    -------
    markdown : str
        Postmortem with the sections Summary, Impact, Timeline, Root cause, Detection,
        Resolution, Action items and Evidence appendix.
    """
    diagnosis = state.get("diagnosis") or {}
    cause_header = (
        f"Category: `{diagnosis.get('root_cause_category')}`, confidence "
        f"{diagnosis.get('confidence')}, runbook `{diagnosis.get('runbook_id')}`"
        if diagnosis
        else "No diagnosis was produced."
    )
    detection_facts = [
        f"- Alert fired and reached the agent at {impact_dict['started_at']}: "
        f"{', '.join(impact_dict['alerts'])}"
    ]
    action_items_list = [f"- {item}" for item in narrative_dict["action_items"]] or [
        "- None recorded."
    ]
    sections_list = [
        f"# Postmortem: {state['incident_id']}",
        f"Status: {state.get('status')}",
        "## Summary\n\n" + "\n".join(render_claims(narrative_dict["summary"])),
        "## Impact\n\n" + "\n".join(render_impact(impact_dict)),
        "## Timeline (UTC)\n\n" + timeline,
        "## Root cause\n\n"
        + "\n".join([cause_header, *render_claims(narrative_dict["root_cause"])]),
        "## Detection\n\n"
        + "\n".join([*detection_facts, *render_claims(narrative_dict["detection"])]),
        "## Resolution\n\n"
        + "\n".join(
            [*render_resolution_facts(state), *render_claims(narrative_dict["resolution"])]
        ),
        "## Action items\n\n" + "\n".join(action_items_list),
        "## Evidence appendix\n\n" + "\n".join(render_evidence_appendix(state["evidence_list"])),
    ]
    return "\n\n".join(sections_list) + "\n"


# ============= Entry point =============


def write_postmortem(deps: GraphDeps, state: dict) -> dict | None:
    """
    Generate and write the postmortem of a closed incident.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies; `postmortem_dir` names the output directory.
    state : dict
        Final state including `status`.

    Returns
    -------
    result : dict | None
        `path` (repository-relative when inside the repository), `stats` of the narrative,
        or None when the incident has no alerts or no evidence to cite.
    """
    if deps.postmortem_dir is None or not state.get("alerts") or not state.get("evidence_list"):
        return None
    impact_dict = collect_impact(deps, state)
    narrative_dict, stats_dict = draft_narrative(deps, state, impact_dict)
    audit_rows_list = (
        read_audit(state["incident_id"], db_path=deps.db_path) if deps.o_persist else []
    )
    markdown = render_postmortem(
        state, impact_dict, narrative_dict, render_timeline(audit_rows_list)
    )
    deps.postmortem_dir.mkdir(parents=True, exist_ok=True)
    path = Path(deps.postmortem_dir) / f"{state['incident_id']}.md"
    path.write_text(markdown)
    return {"path": repo_relative(path), "stats": stats_dict}
