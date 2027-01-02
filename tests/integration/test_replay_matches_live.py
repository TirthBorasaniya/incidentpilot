"""A replayed incident returns PromQL results identical to the live run's evidence. Needs at least
one recording under recordings/, and Docker or the program that PROMETHEUS_BINARY names."""

import json

import pytest

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.replay.backend import list_recordings, replay_prometheus
from incidentpilot.tools.promql import PromQLClient

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def promql_evidence(incident: dict) -> list[tuple[dict, list]]:
    """Evidence items of kind promql paired with the raw result stored by the live run."""
    state_dict = incident.get("state_json") or {}
    raw_dict = state_dict.get("evidence_raw_dict") or {}
    return [
        (item, raw_dict[item["evidence_id"]])
        for item in state_dict.get("evidence_list") or []
        if item["kind"] == "promql" and item["evidence_id"] in raw_dict
    ]


def by_labels(result_list: list[dict]) -> list[dict]:
    """One-line helper sorting series, whose order differs between memory and a stored block."""
    return sorted(result_list, key=lambda series: json.dumps(series["metric"], sort_keys=True))


def test_replayed_promql_matches_live_evidence():
    recordings_list = list_recordings(REPO_ROOT / load_config("replay.yaml")["recordings_dir"])
    recordings_list = [rec for rec in recordings_list if rec.agent_incidents_list]
    if not recordings_list:
        pytest.skip("no recordings with agent incidents; run scripts/run_live_incidents.py")
    recording = recordings_list[0]
    incident = recording.agent_incidents_list[0]
    evidence_pairs = promql_evidence(incident)
    assert evidence_pairs, "the live run stored no raw PromQL evidence"
    eval_ts = recording.eval_ts(0)
    assert eval_ts is not None

    with replay_prometheus(recording) as prometheus_url:
        client = PromQLClient(prometheus_url)
        for item, live_result in evidence_pairs:
            query = item["query"]
            if query["type"] == "range":
                replayed = client.range(
                    query["expr"], eval_ts, query["minutes"], query["step_seconds"]
                )
            else:
                replayed = client.instant(query["expr"], eval_ts)
            assert by_labels(replayed) == by_labels(live_result), (
                f"mismatch for {item['evidence_id']}: {query['expr']}"
            )
