"""Tests of the unattended recording: the loop that saves, repeats and continues, the containers it
starts, and the checks before the start."""

import json
import re
import socket
import subprocess
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import groq
import httpx
import pytest
import yaml

from incidentpilot.common import status
from incidentpilot.common.config import load_config
from incidentpilot.eval import recording_checks, recording_stack
from incidentpilot.eval.live_setup import planned_incidents
from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault
from incidentpilot.eval.recording import (
    UnattendedRecording,
    fault_incident,
    is_recorded,
    outcome_problem,
    take_lock,
)
from incidentpilot.eval.recording_checks import MISSING, NOTE, OK
from incidentpilot.eval.recording_stack import (
    AGENT_SERVICES_LIST,
    SANDBOX_SERVICES_LIST,
    STAND_IN_SERVICE,
    RecordingStack,
    StackError,
    recording_environment,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DICT = {"attempts_per_incident": 2, "limit_wait_seconds": 8640, "max_limit_waits": 2}
PLANNED_LIST = [{"incident_id": f"i-{number}", "fault_id": "F3"} for number in (1, 2, 3)]


def agent_incident(incident_id: str, *alert_names: str, state=status.REJECTED, **metrics) -> dict:
    return {
        "id": incident_id,
        "status": state,
        "alerts": [{"alertname": name} for name in alert_names],
        "metrics_json": metrics,
    }


def outcome(planned: dict, *incidents: dict) -> dict:
    entry = FaultManifestEntry(
        incident_id=planned["incident_id"],
        fault_id=planned["fault_id"],
        backend="compose",
        split="dev",
        seed=1,
        **expected_fields_for_fault(planned["fault_id"]),
    )
    return {
        "incident_id": planned["incident_id"],
        "agent_incidents": list(incidents) or [agent_incident("a", "FeatureStalenessHigh")],
        "manifest": entry.model_dump(mode="json"),
        "timing": {
            "injected_at": "2026-10-01T12:00:00+00:00",
            "closed_at": "2026-10-01T12:09:00+00:00",
        },
        "o_quiet_before": True,
    }


class FakeRecorder:
    """Writes the file that marks a recording as complete, as the recorder does at its end."""

    def __init__(self, recordings_dir: Path):
        self.recordings_dir = recordings_dir
        self.saved_list: list[tuple] = []

    def record(self, entry, agent_ids, start, end, live_timing, details):
        (self.recordings_dir / entry.incident_id).mkdir(parents=True, exist_ok=True)
        (self.recordings_dir / entry.incident_id / "meta.json").write_text("{}")
        self.saved_list.append((entry.incident_id, agent_ids, details))


def recording(tmp_path, answers_dict: dict) -> tuple[UnattendedRecording, list]:
    """A recording whose harness answers from a list per incident, and the list of what it did."""
    calls_list: list = []

    def run_incident(planned, o_approve):
        assert o_approve is False
        calls_list.append(planned["incident_id"])
        answers_list = answers_dict.get(planned["incident_id"]) or [outcome(planned)]
        answer = answers_list.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    run = UnattendedRecording(
        SimpleNamespace(run_incident=run_incident),
        FakeRecorder(tmp_path),
        SimpleNamespace(restart=lambda: calls_list.append("restart")),
        CONFIG_DICT,
        lambda planned: {"git_sha": "abc1234"},
        say=lambda text: None,
        sleep=calls_list.append,
    )
    return run, calls_list


# ============= Loop =============


def test_every_incident_is_saved_before_the_next_begins_and_a_new_start_continues(tmp_path):
    """Ctrl-C during the second incident costs only that one."""
    first, calls_list = recording(tmp_path, {"i-2": [KeyboardInterrupt()]})
    reported_list: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        first.run(PLANNED_LIST, lambda planned: reported_list.append(planned["incident_id"]))

    assert calls_list == ["i-1", "i-2"] and reported_list == ["i-1"]
    assert is_recorded(tmp_path, "i-1") and not is_recorded(tmp_path, "i-2")

    second, calls_list = recording(tmp_path, {})
    assert second.run(PLANNED_LIST, lambda planned: None) == {}
    assert calls_list == ["i-2", "i-3"]
    assert second.recorder.saved_list[0][2] == {"git_sha": "abc1234"}


def test_a_recording_that_was_interrupted_while_saving_is_made_again(tmp_path):
    """The folder exists, but not the file that is written last."""
    (tmp_path / "i-1").mkdir()
    (tmp_path / "i-1" / "manifest.json").write_text("{}")
    run, calls_list = recording(tmp_path, {})

    run.run(PLANNED_LIST[:1], lambda planned: None)

    assert calls_list == ["i-1"] and is_recorded(tmp_path, "i-1")


def test_a_failed_incident_gets_a_clean_start_and_never_stops_the_others(tmp_path):
    """The second attempt follows a restart. After the last one the run goes on, and every failure
    is kept with its reason."""
    stopped = outcome(
        PLANNED_LIST[1],
        agent_incident("a", "FeatureStalenessHigh", state=status.FAILED, error="Qdrant is gone"),
    )
    run, calls_list = recording(
        tmp_path, {"i-1": [RuntimeError("no connection\nmore")], "i-2": [stopped, stopped]}
    )

    problems_dict = run.run(PLANNED_LIST, lambda planned: None)

    assert calls_list == ["i-1", "restart", "i-1", "i-2", "restart", "i-2", "i-3"]
    assert problems_dict == {"i-2": "the agent stopped: Qdrant is gone"}
    assert [saved[0] for saved in run.recorder.saved_list] == ["i-1", "i-3"]
    kept_list = [json.loads(path.read_text()) for path in (tmp_path / "failed").iterdir()]
    assert "RuntimeError: no connection" in [kept["problem"] for kept in kept_list]


@pytest.mark.parametrize(("asked", "waited"), [(864.0, 8640.0), (40_000.0, 40_000.0)])
def test_a_used_up_daily_limit_is_waited_out_without_costing_an_attempt(tmp_path, asked, waited):
    """The wait is long enough for a whole incident, not only for the next request."""
    failed = agent_incident(
        "a", "FeatureStalenessHigh", state=status.FAILED, retry_after_seconds=asked
    )
    limited = outcome(PLANNED_LIST[0], failed)
    run, calls_list = recording(tmp_path, {"i-1": [limited, limited, outcome(PLANNED_LIST[0])]})

    assert run.run(PLANNED_LIST[:1], lambda planned: None) == {}
    assert calls_list == ["i-1", waited, "i-1", waited, "i-1"]


def test_waiting_for_a_limit_ends(tmp_path):
    """After the allowed number of waits, a limit counts like any other failure."""
    failed = agent_incident(
        "a", "FeatureStalenessHigh", state=status.FAILED, retry_after_seconds=864.0
    )
    answers_list = [outcome(PLANNED_LIST[0], failed) for _ in range(9)]
    run, calls_list = recording(tmp_path, {"i-1": answers_list})

    assert "i-1" in run.run(PLANNED_LIST[:1], lambda planned: None)
    assert calls_list.count("i-1") == 4 and calls_list.count(8640.0) == 2


def test_a_limit_that_only_hit_another_incident_is_waited_out_before_the_next(tmp_path):
    """The fault's own incident is complete and saved. Without a next one there is no wait."""
    own = agent_incident("own", "FeatureStalenessHigh")
    other = agent_incident(
        "other", "DriftMonitorStale", state=status.FAILED, retry_after_seconds=864.0
    )
    limited_list = [outcome(planned, own, other) for planned in PLANNED_LIST[:2]]
    run, calls_list = recording(tmp_path, {"i-1": limited_list[:1], "i-2": limited_list[1:]})

    assert run.run(PLANNED_LIST[:2], lambda planned: None) == {}
    assert calls_list == ["i-1", 8640.0, "i-2"]


def test_the_incident_of_the_fault_is_found_among_others_and_stored_first(tmp_path):
    """An unrelated alert that arrives first opens an incident that is not the one to score."""
    other = agent_incident("other", "DriftMonitorStale")
    own = agent_incident("own", "FeatureStalenessHigh")
    run, _ = recording(tmp_path, {"i-1": [outcome(PLANNED_LIST[0], other, own)]})

    run.run(PLANNED_LIST[:1], lambda planned: None)

    assert run.recorder.saved_list[0][1] == ["own", "other"]
    redis_down = outcome({"incident_id": "i-9", "fault_id": "F7"})["manifest"]
    entry = FaultManifestEntry.model_validate(redis_down)
    symptom, root = agent_incident("s", "ServingErrorRateHigh"), agent_incident("r", "ServiceDown")
    assert fault_incident(entry, [symptom, root]) is root
    assert fault_incident(entry, [other, symptom]) is symptom
    assert fault_incident(entry, [other]) is None


@pytest.mark.parametrize(
    ("incident", "problem"),
    [
        (agent_incident("a", "FeatureStalenessHigh"), ""),
        (agent_incident("a", "FeatureStalenessHigh", state=status.ESCALATED), ""),
        (agent_incident("a", "DriftMonitorStale"), "no alert of the fault"),
        (agent_incident("a", "FeatureStalenessHigh", state=status.INVESTIGATING), "did not finish"),
    ],
)
def test_only_a_closed_incident_of_the_fault_is_a_recording(incident, problem):
    """What the agent concluded plays no part: a wrong diagnosis is saved like a right one."""
    found = outcome_problem(outcome(PLANNED_LIST[0], incident))

    assert problem in found and bool(problem) == bool(found)


def test_an_incident_that_began_during_another_alert_is_no_recording():
    """What the agent saw would be a mix of two faults."""
    mixed = {**outcome(PLANNED_LIST[0]), "o_quiet_before": False}

    assert "still firing" in outcome_problem(mixed)


def test_a_second_recording_is_refused_until_the_first_one_has_ended(tmp_path):
    """The second would replace the containers of the first. A process that is killed gives the lock
    back, because the system closes its files."""
    path = tmp_path / "new" / "recording.lock"
    first = take_lock(path)

    assert first is not None
    assert take_lock(path) is None
    first.close()
    assert take_lock(path) is not None


# ============= Containers =============


class ResetLoader(yaml.SafeLoader):
    """Reads `!reset`, with which a later Compose file removes a value of an earlier one."""


ResetLoader.add_constructor("!reset", lambda loader, node: "removed")


def compose_services(name: str) -> dict:
    return yaml.load((REPO_ROOT / name).read_text(), ResetLoader)["services"]


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """A stack whose Docker commands are only written down, and the list of these commands."""
    commands_list: list[list[str]] = []

    def run(command, **kwargs):
        assert command[:2] == ["docker", "compose"]
        commands_list.append(command[command.index("rehearsal") + 1 :])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(recording_stack.subprocess, "run", run)
    monkeypatch.setattr(recording_stack, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(recording_stack, "WEBHOOK_TOKEN_PATH", tmp_path / "recording" / "token")
    monkeypatch.setenv("WEBHOOK_TOKEN", "hook")
    made = RecordingStack(SimpleNamespace(), tmp_path / "docker.log", False, 0.0, lambda text: None)
    monkeypatch.setattr(made, "missing_from_sandbox", lambda: "")
    monkeypatch.setattr(made, "missing_from_agent", lambda: "")
    return made, commands_list


def test_the_agent_starts_after_the_sandbox_is_quiet_and_then_the_runbooks_are_indexed(stack):
    """An alert of the start would open an incident and use up requests of the model."""
    made, commands_list = stack
    order_list: list[str] = []
    made.missing_from_sandbox = lambda: order_list.append(f"quiet after {len(commands_list)}") or ""

    made.start()

    assert [command[0] for command in commands_list] == ["down", "build", "up", "up", "exec"]
    # an interrupted bad deploy or corrupt batch would otherwise still be there
    assert "--volumes" in commands_list[0]
    assert commands_list[2][3:] == SANDBOX_SERVICES_LIST
    assert commands_list[3][3:] == AGENT_SERVICES_LIST
    assert order_list == ["quiet after 3"]
    assert commands_list[4][-1] == "scripts/index_runbooks.py"


@pytest.mark.parametrize("o_rehearsal", [True, False])
def test_the_stand_in_answers_only_in_a_rehearsal(stack, o_rehearsal):
    """A recording asks Groq, whatever address the environment names."""
    made, commands_list = stack
    made.o_rehearsal = o_rehearsal
    given_key = "given"
    environment_dict = recording_environment(given_key, o_rehearsal)

    made.start()

    assert (STAND_IN_SERVICE in commands_list[2]) is o_rehearsal
    assert (environment_dict["GROQ_API_KEY"] == given_key) is not o_rehearsal
    assert (environment_dict["GROQ_BASE_URL"] == "https://api.groq.com") is not o_rehearsal


def test_a_failed_docker_command_reports_the_end_of_its_output(tmp_path, monkeypatch):
    """The reason is in the message, and everything is in the log."""

    def run(command, stdout, **kwargs):
        stdout.write("\n".join(f"line {number}" for number in range(100)))
        stdout.flush()
        return SimpleNamespace(returncode=17)

    monkeypatch.setattr(recording_stack.subprocess, "run", run)
    made = RecordingStack(SimpleNamespace(), tmp_path / "docker.log", False, 0.0)

    with pytest.raises(StackError, match="docker compose build failed") as caught:
        made.compose("build")

    assert "line 99" in str(caught.value) and "line 50" not in str(caught.value)
    assert "line 50" in (tmp_path / "docker.log").read_text()


def test_services_that_do_not_become_ready_end_the_start_with_the_reason(stack):
    """An unreachable service counts as not ready, not as an error of its own."""
    made, _ = stack

    def unreachable() -> str:
        raise httpx.ConnectError("refused")

    with pytest.raises(StackError, match="no metrics yet from redis"):
        made.wait_until_ready(lambda: "no metrics yet from redis")
    with pytest.raises(StackError, match="ConnectError"):
        made.wait_until_ready(unreachable)


def test_stopping_goes_on_when_a_docker_command_fails(stack, monkeypatch):
    """The logs are worth less than containers that keep running."""
    made, commands_list = stack
    compose = made.compose

    def failing(*arguments):
        compose(*arguments)
        if arguments[0] == "logs":
            raise StackError("no logs")

    monkeypatch.setattr(made, "compose", failing)
    made.stop()

    assert [command[0] for command in commands_list] == ["stats", "logs", "down"]


def test_the_recording_takes_nothing_from_the_env_file():
    """Every service that reads .env loses it, and the agent gets each address and token from the
    recording instead. Slack stays off, because nothing passes its tokens."""
    files_list = ["docker-compose.yml", "sandbox/compose.sandbox.yml"]
    layer = compose_services("sandbox/compose.recording.yml")
    readers_set = {
        name
        for file in files_list
        for name, service in compose_services(file).items()
        if "env_file" in service
    }
    given: dict[str, str] = {}
    for file in [*files_list, "sandbox/compose.recording.yml"]:
        given |= compose_services(file)["incidentpilot"]["environment"]

    assert readers_set == {"incidentpilot", "executor"}
    assert all(layer[name]["env_file"] == "removed" for name in readers_set)
    assert {"PROFILE", "LOG_DIR", "PROMETHEUS_URL", "QDRANT_URL"} <= set(given)
    assert {"DB_PATH", "CHECKPOINT_DB_PATH", "WEBHOOK_TOKEN", "ADMIN_TOKEN"} <= set(given)
    assert {"GROQ_API_KEY", "GROQ_BASE_URL"} <= set(given)
    assert given["INJECTOR_TOKEN"] == given["MODEL_SERVER_ADMIN_TOKEN"] == ""
    assert not any("SLACK" in name for name in given)
    # a variable that the files fill in comes from the recording, or its value is fixed
    filled_in_set = {
        name
        for file in [*files_list, "sandbox/compose.recording.yml"]
        for name in re.findall(r"\$\{([A-Z_]+)", (REPO_ROOT / file).read_text())
    }
    assert filled_in_set - set(recording_environment("k", False)) == {"RETRAIN_INTERVAL_SECONDS"}
    assert layer["retrain-job"]["environment"]["RETRAIN_INTERVAL_SECONDS"] == "300"


def test_the_recording_shares_no_container_and_starts_nothing_that_executes():
    """Every fixed name is replaced, so a stack that exists already is left alone."""
    layer = compose_services("sandbox/compose.recording.yml")
    base = compose_services("docker-compose.yml")
    started_set = {*SANDBOX_SERVICES_LIST, *AGENT_SERVICES_LIST}

    for name in started_set & set(base):
        assert layer[name]["container_name"].startswith("incidentpilot-recording-")
    assert layer["prometheus"]["container_name"] == recording_stack.PROMETHEUS_CONTAINER
    assert layer["fault-injector"]["environment"]["COMPOSE_PROJECT_NAME"] == recording_stack.PROJECT
    assert started_set <= set(base) | set(compose_services("sandbox/compose.sandbox.yml"))
    assert "executor" not in started_set


def test_the_checked_ports_are_those_that_the_started_services_publish():
    """A port that is taken shows before the start, not as an error of Docker."""
    files_list = [
        "docker-compose.yml",
        "sandbox/compose.sandbox.yml",
        "sandbox/compose.recording.yml",
    ]
    published_set = {
        int(port.split(":")[1])
        for file in files_list
        for name, service in compose_services(file).items()
        if name in {*SANDBOX_SERVICES_LIST, *AGENT_SERVICES_LIST, STAND_IN_SERVICE}
        for port in service.get("ports", [])
    }

    assert sorted(published_set) == load_config("eval/recording.yaml")["ports"]


def test_every_start_has_tokens_of_its_own():
    """Nothing has to be generated or stored by hand."""
    first, second = recording_environment("k", False), recording_environment("k", False)

    for name in recording_stack.SECRET_NAMES_LIST:
        assert len(first[name]) == 64 and first[name] != second[name]


# ============= Checks =============

LIMITS_DICT = {
    "x-ratelimit-limit-requests": "100",
    "x-ratelimit-remaining-requests": "99",
    "x-ratelimit-limit-tokens": "8000",
}


def groq_response(
    status_code: int, headers: dict | None = None, content: str = '{"ready": true}'
) -> httpx.Response:
    message = {"role": "assistant", "content": content}
    body = {
        "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        "error": {"message": "why"},
    }
    return httpx.Response(status_code, json=body, headers=headers)


@pytest.mark.parametrize("api_key", ["", "your_groq_api_key_here"])
def test_a_missing_key_says_where_to_get_one(api_key):
    """The placeholder of .env.example counts as missing."""
    check = recording_checks.check_model(api_key, 80)

    assert check.level == MISSING and "https://console.groq.com/keys" in check.text


@pytest.mark.parametrize(
    ("response", "needed", "level", "text"),
    [
        (groq_response(200, LIMITS_DICT), 80, OK, "99 of 100 requests left, 8000 tokens a minute"),
        (groq_response(200, LIMITS_DICT), 120, NOTE, "About 120 are needed"),
        (groq_response(200), 80, OK, "names no limits"),
        (groq_response(200, content=""), 80, MISSING, "not with JSON"),
        (groq_response(401), 80, MISSING, "not valid"),
        (groq_response(404), 80, MISSING, "gives no answer"),
        (groq_response(429, {"retry-after": "1800"}), 80, MISSING, "try again in 30 minutes"),
    ],
)
def test_the_model_is_asked_once_with_the_settings_of_the_agent(
    monkeypatch, response, needed, level, text
):
    """A key that works, a model that exists and settings that it accepts show in one request."""
    requests_list: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests_list.append(request)
        return response

    connection = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(recording_checks.groq, "Groq", partial(groq.Groq, http_client=connection))

    check = recording_checks.check_model("given", needed)

    assert check.level == level and text in check.text
    assert len(requests_list) == 1
    body = json.loads(requests_list[0].content)
    assert body["reasoning_effort"] == "low" and body["max_completion_tokens"] == 2000
    assert body["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(
    ("version", "memory_gb", "compose", "level", "text"),
    [
        ("28.5.1", 7.65, "2.40.3-desktop.1", OK, "7.7 GB"),
        # what Docker reports when its setting says 4 GB
        ("28.5.1", 3.83, "v5.0.1", OK, "3.8 GB"),
        ("28.5.1", 1.9, "2.40.3", MISSING, "Memory limit"),
        ("25.0.0", 8.0, "2.23.0", MISSING, "has version 2.23.0"),
        ("25.0.0", 8.0, "", MISSING, "Compose is missing"),
        ("", 0.0, "2.40.3", MISSING, "start Docker Desktop"),
    ],
)
def test_docker_is_checked_for_version_and_memory(
    monkeypatch, version, memory_gb, compose, level, text
):
    """Docker reports a little less memory than its setting says, which is no reason to stop."""
    info = json.dumps({"ServerVersion": version, "MemTotal": memory_gb * 2**30})
    monkeypatch.setattr(recording_checks.shutil, "which", lambda name: "/usr/local/bin/docker")
    monkeypatch.setattr(
        recording_checks,
        "command_output",
        lambda *command: info if command[1] == "info" else compose,
    )

    check = recording_checks.check_docker(4)

    assert check.level == level and text in check.text


def test_a_used_port_is_named_unless_an_interrupted_recording_holds_it(monkeypatch):
    """The next start replaces the containers of an interrupted one."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        monkeypatch.setattr(recording_checks, "command_output", lambda *command: "")
        used = recording_checks.check_ports([port])
        monkeypatch.setattr(recording_checks, "command_output", lambda *command: "4f2a")
        own = recording_checks.check_ports([port])

    assert used.level == MISSING and str(port) in used.text
    assert own.level == OK


def test_uncommitted_code_stops_a_recording_because_the_results_name_a_commit(monkeypatch):
    """Otherwise the commit in the results file would not hold the code that ran."""
    monkeypatch.setattr(recording_checks, "command_output", lambda *command: "M src/a.py")
    changed = recording_checks.check_code()
    answers_dict = {"status": "", "rev-parse": "abc1234"}
    monkeypatch.setattr(
        recording_checks, "command_output", lambda *command: answers_dict[command[1]]
    )

    assert changed.level == MISSING and "src/a.py" in changed.text
    assert recording_checks.check_code().text == "commit abc1234"


def test_the_checks_of_a_rehearsal_need_neither_a_key_nor_a_commit(monkeypatch):
    """Every check runs, so that all that is missing is known at once."""
    monkeypatch.setattr(recording_checks, "command_output", lambda *command: None)
    config_dict = load_config("eval/recording.yaml")

    rehearsal_list = recording_checks.run_checks(config_dict, "", 10, True)
    recording_list = recording_checks.run_checks(config_dict, "", 10, False)

    assert {check.name for check in recording_list} - {check.name for check in rehearsal_list} == {
        "Code",
        "Groq",
    }


def test_the_command_lists_everything_that_is_missing_and_starts_nothing(tmp_path):
    """Without Docker and without a key, both are named before anything runs."""
    script = REPO_ROOT / "scripts" / "run_live_incidents.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "PYTHONPATH": f"{REPO_ROOT / 'src'}:{REPO_ROOT}",
            "PYTHON_DOTENV_DISABLED": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 1, completed.stderr
    assert "console.groq.com/keys" in completed.stdout
    assert "install Docker Desktop" in completed.stdout
    assert "nothing was started" in completed.stdout


# ============= The ten incidents =============


def test_the_ten_incidents_follow_their_rule():
    """One of every fault and a second one of the two that share an alert, each the first of the
    development split without an unrelated alert, in the order of the plan."""
    plan_list = [
        item
        for item in planned_incidents("compose", "dev")
        if not (item["distractor"] or {}).get("expected_alert")
    ]
    own_dict = {
        fault_id: [item["incident_id"] for item in plan_list if item["fault_id"] == fault_id]
        for fault_id in dict.fromkeys(item["fault_id"] for item in plan_list)
    }
    first_list = [ids_list[0] for ids_list in own_dict.values()]

    assert load_config("eval/recording.yaml")["incidents"] == [
        *first_list,
        own_dict["F1"][1],
        own_dict["F5"][1],
    ]
