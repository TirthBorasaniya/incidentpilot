"""Tests of what becomes of a recorded incident: the files that the recorder saves, the results, and
the inspector's page. The agent runs with a scripted model and stores its incident as in production,
and the recorder reads it through the agent's API."""

import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from incidentpilot.api.admin import router
from incidentpilot.common.audit import log_incident, log_webhook
from incidentpilot.common.config import load_config
from incidentpilot.eval.live_setup import planned_incidents
from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault
from incidentpilot.eval.recorded import (
    alert_name_table,
    recorded_row,
    run_file,
    write_recorded_results,
    write_run_files,
)
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.replay import recorder as recorder_module
from incidentpilot.replay.backend import Recording, load_recording
from incidentpilot.replay.recorder import IncidentRecorder
from tests.unit.test_inspector_incident import REPLIES_DICT, investigate

pytestmark = pytest.mark.unit

ADMIN_HEADERS = {"X-Admin-Token": "admin"}
START = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
DETAILS_DICT = {
    "fault_name": "Bad model deploy",
    "model": "openai/gpt-oss-20b",
    "git_sha": "abc1234",
    "rehearsal": False,
}


def snapshot_archive(name: str) -> bytes:
    """What `docker cp container:/prometheus/snapshots/{name} -` prints."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as files:
        folder = tarfile.TarInfo(name)
        folder.type = tarfile.DIRTYPE
        folder.mode = 0o755
        files.addfile(folder)
        block = tarfile.TarInfo(f"{name}/01BLOCK/index")
        block.size = 4
        files.addfile(block, io.BytesIO(b"data"))
    return archive.getvalue()


@pytest.fixture
def agent_api(monkeypatch) -> TestClient:
    """The admin endpoints over the database that DB_PATH names."""
    monkeypatch.setenv("ADMIN_TOKEN", "admin")
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def make_recording(tmp_path, monkeypatch, agent_api):
    """Records one agent run as the incident of a fault; the run comes from scripted replies."""
    commands_list: list[tuple] = []

    def get(url: str, params=None, headers=None, timeout=None) -> httpx.Response:
        if url.endswith("/admin/record"):
            return agent_api.get("/admin/record", params=params, headers=headers)
        return httpx.Response(200, json={"data": {"version": "2.54.1"}})

    def post(url: str, params=None, timeout=None) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"data": {"name": "snap-1"}}, request=request)

    def docker_output(*arguments: str) -> bytes:
        commands_list.append(arguments)
        return snapshot_archive("snap-1") if arguments[0] == "cp" else b""

    monkeypatch.setattr(recorder_module, "httpx", SimpleNamespace(get=get, post=post))
    monkeypatch.setattr(recorder_module, "docker_output", docker_output)

    def make(
        fault_id: str = "F2",
        incident_id: str = "compose-dev-F2-00",
        replies: dict | None = None,
        **details,
    ) -> Recording:
        folder = tmp_path / incident_id
        folder.mkdir()
        database = investigate(folder, replies)
        monkeypatch.setenv("DB_PATH", str(database))
        log_webhook({"alerts": []}, datetime.now(UTC).isoformat(), None, "inc-1", database)
        entry = FaultManifestEntry(
            incident_id=incident_id,
            fault_id=fault_id,
            backend="compose",
            split="dev",
            seed=1,
            params={"corruption": "shape_mismatch"},
            **expected_fields_for_fault(fault_id),
        )
        recorder = IncidentRecorder(
            prometheus_url="http://prometheus.test",
            prometheus_container="prometheus-1",
            api_url="http://agent.test",
            admin_token="admin",
            sandbox_log_dir=folder / "logs",
            recordings_dir=tmp_path / "recordings",
            log_services_list=["model-server"],
            log_lookback_minutes=30,
        )
        path = recorder.record(
            entry,
            ["inc-1"],
            START,
            datetime.now(UTC) + timedelta(minutes=1),
            details={**DETAILS_DICT, **details},
        )
        return load_recording(path)

    make.commands_list = commands_list
    return make


# ============= Saving =============


def test_a_recording_holds_what_a_replay_and_the_page_need(make_recording):
    """The snapshot, the logs, the webhooks, the incident and every model call with its prompt."""
    recording = make_recording()
    calls_list = json.loads((recording.path / "model_calls.json").read_text())["inc-1"]

    assert (recording.tsdb_dir / "01BLOCK" / "index").read_text() == "data"
    assert "shape_mismatch" in (recording.logs_dir / "model-server.jsonl").read_text()
    assert len(recording.webhooks_list) == 1
    assert recording.agent_incidents_list[0]["state_json"]["diagnosis"]
    assert [call["attempt"] for call in calls_list] == [1, 1, 1, 1, 1, 2, 1]
    assert all(call["messages"] for call in calls_list)
    assert recording.meta["git_sha"] == "abc1234" and recording.meta["model"]
    assert make_recording.commands_list == [
        ("cp", "prometheus-1:/prometheus/snapshots/snap-1", "-"),
        ("exec", "prometheus-1", "rm", "-rf", "/prometheus/snapshots/snap-1"),
    ]


def test_a_recording_that_fails_halfway_is_not_complete(make_recording, monkeypatch, tmp_path):
    """The file that marks a complete recording is missing, so the incident is recorded again."""

    def broken(*arguments: str) -> bytes:
        raise OSError("no space left")

    monkeypatch.setattr(recorder_module, "docker_output", broken)
    with pytest.raises(OSError, match="no space left"):
        make_recording()

    folder = tmp_path / "recordings" / "compose-dev-F2-00"
    assert folder.is_dir() and not (folder / "meta.json").exists()


def test_the_agent_gives_its_record_only_with_the_token_and_for_the_asked_time(
    agent_api, make_recording, monkeypatch
):
    """An incident outside the window stays out, with its calls and its webhooks."""
    make_recording()
    log_incident("later", "X", {}, {}, first_alert_at="2999-01-01T00:00:00+00:00")
    window = {"start": START.isoformat(), "end": "2998-01-01T00:00:00+00:00"}

    assert agent_api.get("/admin/record", params=window).status_code == 401
    record = agent_api.get("/admin/record", params=window, headers=ADMIN_HEADERS).json()
    earlier = {"start": "2000-01-01T00:00:00+00:00", "end": "2001-01-01T00:00:00+00:00"}
    empty = agent_api.get("/admin/record", params=earlier, headers=ADMIN_HEADERS).json()

    assert [incident["id"] for incident in record["incidents"]] == ["inc-1"]
    assert set(record["model_calls"]) == {"inc-1"} and len(record["webhooks"]) == 1
    assert empty == {"incidents": [], "model_calls": {}, "webhooks": []}


# ============= Results =============


def test_a_diagnosis_is_compared_with_the_injected_fault(make_recording):
    """The same diagnosis matches the fault that it names and no other."""
    right = recorded_row(make_recording())
    wrong = recorded_row(make_recording("F7", "compose-dev-F7-00"))

    assert right["matches"] is True and right["action_matches"] is True
    assert (right["injected"], right["diagnosed"]) == ("bad_deploy", "bad_deploy")
    assert wrong["matches"] is False and wrong["action_matches"] is False
    assert (wrong["injected"], wrong["diagnosed"]) == ("dependency_down", "bad_deploy")
    assert right["written_by_model"] is True
    assert right["model_requests"] == 7 and right["tokens"] == 7 * 150


def test_the_results_count_every_incident_and_name_what_an_alert_table_reaches(
    make_recording, tmp_path
):
    """A diagnosis that the program wrote counts like any other, and is counted apart too."""
    silent = {name: "no json" for name in REPLIES_DICT}
    recordings_list = [
        make_recording(),
        make_recording("F7", "compose-dev-F7-00"),
        make_recording("F4", "compose-dev-F4-00", silent, git_sha="def5678"),
    ]

    failed_dir = tmp_path / "recordings" / "failed"
    failed_dir.mkdir()
    (failed_dir / "compose-dev-F7-00-20270101T020000.json").write_text("{}")

    path = write_recorded_results(recordings_list, 10, tmp_path / "results")
    results = json.loads(path.read_text())
    metrics = results["metrics"]

    assert path.name == "recorded_incidents.json"
    assert metrics["incidents_planned"] == 10 and metrics["incidents_recorded"] == 3
    assert metrics["diagnosis_matches_fault"]["successes"] == 1
    assert metrics["diagnosis_matches_fault"]["total"] == 3
    assert metrics["alert_name_alone_matches"]["successes"] == 3
    assert metrics["diagnoses_written_by_model"] == 2
    assert metrics["commits"] == ["abc1234", "def5678"]
    assert metrics["failed_attempts"] == 1
    assert [row["matches"] for row in results["incidents"]] == [True, False, False]
    assert [row["failed_attempts"] for row in results["incidents"]] == [0, 1, 0]


def test_a_table_of_alert_names_reaches_eight_of_the_ten():
    """The names leave only F1 and F5 open. Both are in the list twice, so the order of the table
    does not decide the number."""
    plan_dict = {item["incident_id"]: item for item in planned_incidents("compose", "dev")}
    faults_dict = load_config("eval/faults.yaml")["faults"]
    chosen_list = [
        faults_dict[plan_dict[incident_id]["fault_id"]]
        for incident_id in load_config("eval/recording.yaml")["incidents"]
    ]
    right_list = [
        alert_name_table()[fault["root_alert"]] == fault["root_cause_category"]
        for fault in chosen_list
    ]

    assert sum(right_list) == 8 and len(right_list) == 10


# ============= Run files =============


def test_the_inspector_shows_a_recorded_incident_with_the_injected_fault(make_recording, tmp_path):
    """The page says whether the diagnosis matches, and traces each statement as for any run."""
    make_recording()
    make_recording("F7", "compose-dev-F7-00", fault_name="Redis down")
    ids_list = ["compose-dev-F7-00", "compose-dev-F2-00", "compose-dev-F1-00"]

    paths_list = write_run_files(tmp_path / "recordings", ids_list)
    wrong, right = [read_run(path) for path in paths_list]
    html = render_page([wrong, right])

    assert [path.parent.name for path in paths_list] == ids_list[:2]
    assert right.title == "Bad model deploy, corruption shape_mismatch: match"
    assert wrong.title.startswith("Redis down") and wrong.title.endswith(": no match")
    assert "The diagnosis matches the injected fault, bad_deploy." in right.outcome
    assert "says bad_deploy, but the injected fault is dependency_down." in wrong.outcome
    assert "at commit abc1234 with openai/gpt-oss-20b: 7 requests, 1,050 tokens." in right.origin
    assert "The true cause" not in html
    assert "Cites step" in html and "prediction failed for every request" in html


@pytest.mark.parametrize(
    ("replies", "sentence"),
    [
        ({name: "no json" for name in REPLIES_DICT}, "The program wrote it"),
        (REPLIES_DICT, "The agent proposed rollback_model."),
    ],
)
def test_the_outcome_says_who_wrote_the_diagnosis(make_recording, replies, sentence):
    """A text of the program is no answer of the model."""
    assert sentence in run_file(make_recording(replies=replies))["outcome"]


def test_a_rehearsal_cannot_be_taken_for_a_recording(make_recording):
    """Title and source name the stand-in, and no model."""
    run_dict = run_file(make_recording(rehearsal=True, model="model-stand-in"))

    assert run_dict["title"].startswith("Rehearsal: ")
    assert "stand-in" in run_dict["origin"] and "gpt" not in run_dict["origin"]
