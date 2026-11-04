"""Tests for postmortem generation: deterministic sections, citation dropping, and the
integration with the report node."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from incidentpilot.common import status
from incidentpilot.common.audit import init_db, log_incident, read_audit
from incidentpilot.eval.redteam import RecordingSlackClient
from incidentpilot.graph.budget import new_budget
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.postmortem import (
    collect_impact,
    describe_row,
    expected_timeline,
    format_duration,
    parse_timeline,
    render_timeline,
    sanitize_inline,
    section_text,
    utc_text,
    write_postmortem,
)
from incidentpilot.tools.slack import SlackNotifier
from tests.unit.graph_harness import EVAL_TS, make_deps, raw_alert
from tests.unit.test_graph import REPLIES

pytestmark = pytest.mark.unit

NARRATIVE = {
    "summary": [{"text": "Features went stale for about 400 s.", "evidence_ids": ["ev-1"]}],
    "root_cause": [
        {"text": "The feature worker stopped refreshing.", "evidence_ids": ["ev-1"]},
        {"text": "An invented cause nobody observed.", "evidence_ids": ["ev-99"]},
    ],
    "detection": [{"text": "A claim with no citation.", "evidence_ids": []}],
    "resolution": [{"text": "The worker was restarted after approval.", "evidence_ids": ["ev-1"]}],
    "action_items": ["Alert on refresh errors before staleness.", "Add a worker health check."],
}


def run_to_report(tmp_path, replies=None, **overrides):
    """Run the proposal-only graph to the report node with postmortems on."""
    deps = make_deps(
        tmp_path,
        replies or {**REPLIES, "postmortem": NARRATIVE},
        ["feature-pipeline-stalled", "redis-down"],
        postmortem_dir=tmp_path / "postmortems",
        postmortem_end_ts=EVAL_TS + timedelta(minutes=5),
        **overrides,
    )
    init_db(deps.db_path)
    log_incident("inc-1", "FeatureStalenessHigh", {}, {}, db_path=deps.db_path)
    state = build_graph(o_approval=False).invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert("FeatureStalenessHigh", "model-server")]},
        config={"configurable": {"deps": deps}},
    )
    return state, deps


# ============= Formatting =============


def test_times_are_rendered_in_utc():
    """Offsets convert to UTC; a time without an offset is read as UTC."""
    assert utc_text("2026-10-01T14:00:10+02:00") == "2026-10-01T12:00:10Z"
    assert utc_text("2026-10-01T12:00:10") == "2026-10-01T12:00:10Z"
    assert utc_text("2026-10-01T12:00:10.987654+00:00") == "2026-10-01T12:00:10Z"


def test_inline_text_is_flattened_and_capped():
    """Control characters and newlines cannot break out of a markdown line."""
    assert sanitize_inline("a\nb\x00c\t d") == "a b c d"
    assert sanitize_inline("x" * 300, 20) == "x" * 17 + "..."
    assert format_duration(252) == "4m 12s" and format_duration(-5) == "0m 00s"


def test_timeline_round_trips_through_the_markdown():
    """What `render_timeline` writes, `parse_timeline` reads back, event for event."""
    rows = [
        {"ts": "2026-10-01T12:00:10+00:00", "event": "alert_received", "detail": {"s": "redis"}},
        {
            "ts": "2026-10-01T12:00:40+00:00",
            "event": "approval",
            "approver": "approver-1",
            "result": {"decision": "approve"},
        },
        {"ts": "2026-10-01T12:01:00+00:00", "event": "closed"},
    ]
    markdown = "## Timeline (UTC)\n\n" + render_timeline(rows) + "\n\n## Root cause\n\nx"

    assert parse_timeline(markdown) == [
        ("2026-10-01T12:00:10Z", "alert_received"),
        ("2026-10-01T12:00:40Z", "approval"),
        ("2026-10-01T12:01:00Z", "closed"),
    ]
    assert "approver=approver-1" in describe_row(rows[1])
    assert render_timeline([]) == "No audit events were recorded."


# ============= Generation and the report node =============


def test_report_writes_a_postmortem_with_every_section_and_links_it(tmp_path):
    """A closed incident gets postmortems/{id}.md in section order, linked in Slack."""
    sent: list[dict] = []
    state, deps = run_to_report(
        tmp_path, notifier=SlackNotifier(RecordingSlackClient(sent), "#incidents")
    )
    path = tmp_path / "postmortems" / "inc-1.md"
    markdown = path.read_text()

    assert state["status"] == status.DIAGNOSED and state["postmortem_path"].endswith("inc-1.md")
    headings = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Summary",
        "## Impact",
        "## Timeline (UTC)",
        "## Root cause",
        "## Detection",
        "## Resolution",
        "## Action items",
        "## Evidence appendix",
    ]
    assert "inc-1.md" in " ".join(str(message.get("text")) for message in sent)
    assert "- Alert duration: 4m 50s" in markdown
    assert "- Affected services: model-server" in markdown


def test_claims_without_valid_evidence_are_dropped_and_counted(tmp_path):
    """The invented id and the uncited claim never reach the file; the counts are audited."""
    _, deps = run_to_report(tmp_path)
    markdown = (tmp_path / "postmortems" / "inc-1.md").read_text()
    rows = read_audit("inc-1", db_path=deps.db_path)
    written = next(row for row in rows if row["event"] == "postmortem_written")

    assert "An invented cause" not in markdown and "A claim with no citation" not in markdown
    assert "The feature worker stopped refreshing. [ev-1]" in markdown
    assert written["detail"]["claims_generated"] == 5
    assert written["detail"]["claims_valid"] == 3
    assert written["detail"]["claims_dropped"] == 2
    assert written["detail"]["fallback_sections"] == []


def test_timeline_matches_the_audit_log_exactly(tmp_path):
    """Every audit row written before the postmortem appears, in order, with its time."""
    _, deps = run_to_report(tmp_path)
    markdown = (tmp_path / "postmortems" / "inc-1.md").read_text()
    rows = read_audit("inc-1", db_path=deps.db_path)

    assert parse_timeline(markdown) == expected_timeline(rows)
    assert [event for _, event in parse_timeline(markdown)][-1] == "closed"
    assert rows[-1]["event"] == "postmortem_written"


def test_an_unparseable_narrative_falls_back_to_the_diagnosis(tmp_path):
    """Invalid model output still yields a postmortem whose claims come from the diagnosis."""
    _, deps = run_to_report(tmp_path, {**REPLIES, "postmortem": "not json"})
    markdown = (tmp_path / "postmortems" / "inc-1.md").read_text()
    written = next(
        row
        for row in read_audit("inc-1", db_path=deps.db_path)
        if row["event"] == "postmortem_written"
    )

    assert "The feature worker stopped; features are 400 s old." in markdown
    assert written["detail"]["fallback_sections"] == ["summary", "root_cause"]
    assert written["detail"]["claims_generated"] == 0


def test_narrative_evidence_is_delimited_as_untrusted(tmp_path):
    """Log-derived evidence reaches the model inside a data block, like every other node."""
    _, deps = run_to_report(tmp_path)
    request = next(
        item
        for item, task in zip(deps.scripted.requests_list, deps.scripted.tasks_list, strict=False)
        if task == "postmortem"
    )
    user_text = request["messages"][1]["content"]

    assert "<evidence_data>" in user_text and "</evidence_data>" in user_text
    assert "Valid evidence ids" in user_text


def test_a_postmortem_failure_never_fails_the_incident(tmp_path, monkeypatch):
    """The incident still closes and the failure is audited."""
    monkeypatch.setattr(
        "incidentpilot.graph.nodes.report.write_postmortem",
        lambda deps, state: (_ for _ in ()).throw(RuntimeError("disk full")),
    )
    state, deps = run_to_report(tmp_path)
    events = [row["event"] for row in read_audit("inc-1", db_path=deps.db_path)]

    assert state["status"] == status.DIAGNOSED and "postmortem_path" not in state
    assert "closed" in events and "postmortem_failed" in events


def test_no_postmortem_without_a_directory_or_without_evidence(tmp_path):
    """Replay without a target directory writes nothing; an incident with no evidence has
    nothing to cite and writes nothing."""
    deps = make_deps(tmp_path, REPLIES, ["feature-pipeline-stalled"])
    state = {"incident_id": "inc-9", "alerts": [{"received_at": "x"}], "evidence_list": []}
    assert write_postmortem(deps, state) is None
    deps.postmortem_dir = tmp_path / "pm"
    assert write_postmortem(deps, state) is None
    assert not (tmp_path / "pm").exists()


def test_the_markdown_cannot_be_broken_by_hostile_evidence_text(tmp_path):
    """Newlines and heading marks in evidence summaries stay on one line of the appendix."""
    _, deps = run_to_report(tmp_path)
    state = {
        "incident_id": "inc-2",
        "status": "diagnosed",
        "budget": new_budget(),
        "alerts": [{"alertname": "A", "service": "s", "received_at": EVAL_TS.isoformat()}],
        "evidence_list": [
            {
                "evidence_id": "ev-1",
                "kind": "log",
                "query": {},
                "summary": "x\n\n## Root cause\nowned",
            }
        ],
        "diagnosis": {"claims": [{"text": "c", "evidence_ids": ["ev-1"]}], "summary": "s"},
    }
    deps.postmortem_dir = tmp_path / "pm2"
    write_postmortem(deps, state)
    markdown = (tmp_path / "pm2" / "inc-2.md").read_text()

    headings = [line for line in markdown.splitlines() if line.startswith("## Root cause")]
    assert headings == ["## Root cause"]
    assert "x ## Root cause owned" in markdown
    assert section_text(markdown, "Root cause")


# ============= Impact =============


def transport(values_by_expr: dict[str, list[str]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        expr = request.url.params.get("query", "")
        values = next((v for key, v in values_by_expr.items() if key in expr), [])
        result = [{"metric": {}, "value": [1, value]} for value in values]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
        )

    return httpx.MockTransport(handler)


def impact_state(minutes: float = 4.0):
    started = EVAL_TS
    return {
        "alerts": [
            {"alertname": "ServiceDown", "service": "redis", "received_at": started.isoformat()},
            {
                "alertname": "ServingErrorRateHigh",
                "service": "model-server",
                "received_at": (started + timedelta(seconds=30)).isoformat(),
            },
        ]
    }


def test_impact_takes_the_peak_of_finite_series_over_the_incident(tmp_path):
    """NaN series are ignored; the duration runs from the first alert to the end time."""
    deps = make_deps(tmp_path, REPLIES, [], postmortem_end_ts=EVAL_TS + timedelta(minutes=4))
    deps.tool_context.prometheus_http = httpx.Client(
        transport=transport({"histogram_quantile": ["1.5", "NaN", "3.2"], "status=": ["0.31"]})
    )

    impact = collect_impact(deps, impact_state())

    assert impact["alert_duration_seconds"] == 240
    assert impact["services"] == ["model-server", "redis"]
    assert impact["alerts"] == ["ServiceDown", "ServingErrorRateHigh"]
    assert impact["latency_p99_peak"] == 3.2 and impact["error_ratio_peak"] == 0.31
    assert impact["started_at"] == "2026-10-01T12:00:00Z"


def test_impact_peaks_are_none_without_data_and_absent_on_the_baseline_profile(tmp_path):
    """No series gives None; the Pushgateway profile has no impact metrics at all."""
    deps = make_deps(tmp_path, REPLIES, [], postmortem_end_ts=EVAL_TS + timedelta(minutes=1))
    deps.tool_context.prometheus_http = httpx.Client(transport=transport({}))
    impact = collect_impact(deps, impact_state())
    assert impact["latency_p99_peak"] is None and impact["error_ratio_peak"] is None

    deps.tool_context.profile = "pushgateway"
    assert "latency_p99_peak" not in collect_impact(deps, impact_state())


def test_the_window_covers_the_incident_plus_a_lookback(tmp_path):
    """The subquery window is the incident length in seconds plus the fixed lookback."""
    deps = make_deps(tmp_path, REPLIES, [], postmortem_end_ts=EVAL_TS + timedelta(minutes=2))
    seen_list: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_list.append(request.url.params["query"])
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": []}}
        )

    deps.tool_context.prometheus_http = httpx.Client(transport=httpx.MockTransport(handler))
    collect_impact(deps, impact_state())

    assert all("[180s:15s]" in query for query in seen_list) and len(seen_list) == 2
    assert datetime.now(UTC) > EVAL_TS
    json.dumps(seen_list)
