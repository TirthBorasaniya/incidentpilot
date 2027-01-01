"""Starts and stops the sandbox and the agent for a recording, in a Compose project of their own."""

import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
import yaml

from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.eval.live import POLL_SECONDS, LiveHarness

# ============= Constants =============

PROJECT = "incidentpilot-recording"
PROMETHEUS_CONTAINER = f"{PROJECT}-prometheus"
COMPOSE_FILES_LIST = [
    "docker-compose.yml",
    "sandbox/compose.sandbox.yml",
    "sandbox/compose.recording.yml",
]
# both images; every sandbox service runs the one that is built for model-server
BUILT_SERVICES_LIST = ["incidentpilot", "model-server"]
SANDBOX_SERVICES_LIST = [
    "prometheus",
    "qdrant",
    "redis",
    "redis-exporter",
    "toxiproxy",
    "model-server",
    "feature-worker",
    "retrain-job",
    "drift-monitor",
    "traffic-gen",
    "fault-injector",
]
# started when the sandbox is quiet, so that no alert of its start opens an incident
AGENT_SERVICES_LIST = ["alertmanager", "incidentpilot"]
# with its volumes, because an interrupted incident leaves its fault in them: a broken model version
# or a corrupt training batch would keep the next start from becoming healthy
DOWN_COMMAND_LIST = ["down", "--volumes", "--remove-orphans"]
STAND_IN_SERVICE = "model-stand-in"
STAND_IN_URL = f"http://{STAND_IN_SERVICE}:8099"
GROQ_URL = "https://api.groq.com"
SECRET_NAMES_LIST = [
    "WEBHOOK_TOKEN",
    "ADMIN_TOKEN",
    "INJECTOR_TOKEN",
    "MODEL_SERVER_ADMIN_TOKEN",
    # Compose insists on it, although the recording does not start Grafana
    "GRAFANA_ADMIN_PASSWORD",
]
WEBHOOK_TOKEN_PATH = REPO_ROOT / "data" / "recording" / "webhook_token"
SHARED_DIRS_LIST = ["data/agent", "data/faults", "data/sandbox-logs", ".cache/llm", "logs"]
DOCKER_TIMEOUT_SECONDS = 1800
SHOWN_LINES = 15
MIN_REQUESTS_PER_SECOND = 5.0
MAX_CLOCK_DIFFERENCE_SECONDS = 5.0


class StackError(RuntimeError):
    """A Docker command failed, or the services did not become ready."""


# ============= Environment =============


def recording_environment(api_key: str, o_rehearsal: bool) -> dict[str, str]:
    """
    Variables that the Compose files and the harness read.

    Parameters
    ----------
    api_key : str
        Groq API key; unused in a rehearsal.
    o_rehearsal : bool
        Ask the stand-in instead of Groq.

    Returns
    -------
    environment_dict : dict[str, str]
        Random tokens that are valid for this start only, the key, and the address of the model.
    """
    return {
        **{name: secrets.token_hex(32) for name in SECRET_NAMES_LIST},
        "GROQ_API_KEY": STAND_IN_SERVICE if o_rehearsal else api_key,
        "GROQ_BASE_URL": STAND_IN_URL if o_rehearsal else GROQ_URL,
        "PWD": str(REPO_ROOT),
    }


@contextmanager
def keep_awake() -> Iterator[None]:
    """Keep a Mac awake while the block runs. Closing its lid still puts it to sleep."""
    command = shutil.which("caffeinate")
    process = (
        subprocess.Popen([command, "-i", "-m", "-s", "-w", str(os.getpid())]) if command else None
    )
    try:
        yield
    finally:
        if process is not None:
            process.terminate()


# ============= Stack =============


class RecordingStack:
    """The containers of a recording."""

    def __init__(
        self,
        harness: LiveHarness,
        log_path: Path,
        o_rehearsal: bool,
        timeout_seconds: float,
        say: Callable[[str], None] = print,
    ):
        """
        Describe the containers; nothing is started.

        Parameters
        ----------
        harness : LiveHarness
            Knows the addresses of the services.
        log_path : Path
            File that receives the output of every Docker command and, before a stop, the logs
            of the containers.
        o_rehearsal : bool
            Start the stand-in for the model too.
        timeout_seconds : float
            Time that the services have to become ready.
        say : Callable[[str], None]
            Prints a progress line.
        """
        self.harness = harness
        self.log_path = log_path
        self.o_rehearsal = o_rehearsal
        self.timeout_seconds = timeout_seconds
        self.say = say

    def compose(self, *arguments: str) -> None:
        """
        Run a Compose command for the recording's project.

        Parameters
        ----------
        *arguments : str
            Command with its arguments, for example `up` and `--detach`.

        Raises
        ------
        StackError
            If the command fails, with the end of its output.
        """
        # .env is not read, because the variables all come from `recording_environment`
        command = ["docker", "compose", "--project-name", PROJECT, "--env-file", os.devnull]
        for name in COMPOSE_FILES_LIST:
            command += ["--file", name]
        command += ["--profile", "sandbox", "--profile", "rehearsal", *arguments]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a+") as log_file:
            log_file.write(f"\n$ docker compose {' '.join(arguments)}\n")
            log_file.flush()
            output_start = log_file.tell()
            try:
                completed = subprocess.run(
                    command,
                    cwd=REPO_ROOT,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    timeout=DOCKER_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise StackError(f"docker compose {arguments[0]} did not end") from error
            if completed.returncode != 0:
                log_file.seek(output_start)
                shown = "\n".join(log_file.read().splitlines()[-SHOWN_LINES:])
                raise StackError(f"docker compose {arguments[0]} failed:\n{shown}")

    # ============= Readiness =============

    def missing_from_sandbox(self) -> str:
        """Name what the sandbox still lacks; empty when it serves traffic and no alert fires."""
        prometheus_url = self.harness.config.prometheus_url
        config = yaml.safe_load((REPO_ROOT / "sandbox/prometheus/prometheus.yml").read_text())
        jobs_set = {job["job_name"] for job in config["scrape_configs"]}
        targets = self.harness.http.get(
            f"{prometheus_url}/api/v1/targets", params={"state": "active"}
        ).json()
        up_set = {
            target["labels"]["job"]
            for target in targets["data"]["activeTargets"]
            if target["health"] == "up"
        }
        if jobs_set - up_set:
            return f"no metrics yet from {', '.join(sorted(jobs_set - up_set))}"
        served = self.harness.http.get(
            f"{prometheus_url}/api/v1/query",
            params={"query": 'sum(rate(sandbox_requests_total{status="ok"}[1m]))'},
        ).json()["data"]["result"]
        if not served or float(served[0]["value"][1]) < MIN_REQUESTS_PER_SECOND:
            return "the model server answers too few requests"
        if alerts_list := self.harness.firing_alerts():
            return f"alerts are firing: {', '.join(sorted(set(alerts_list)))}"
        self.harness.http.get(f"{self.harness.config.injector_url}/health").raise_for_status()
        return ""

    def missing_from_agent(self) -> str:
        """Name what the agent still lacks; empty when it answers and its clock is right."""
        response = self.harness.http.get(f"{self.harness.config.api_url}/health")
        response.raise_for_status()
        if "date" in response.headers:
            difference = parsedate_to_datetime(response.headers["date"]) - datetime.now(UTC)
            if abs(difference.total_seconds()) > MAX_CLOCK_DIFFERENCE_SECONDS:
                return "the clock in Docker is wrong, restart Docker Desktop"
        return ""

    def wait_until_ready(self, missing: Callable[[], str]) -> None:
        """
        Wait until a check finds nothing missing.

        Parameters
        ----------
        missing : Callable[[], str]
            Returns what is missing, or an empty text.

        Raises
        ------
        StackError
            If something is still missing when the time is over.
        """
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                problem = missing()
            except (httpx.HTTPError, KeyError, ValueError) as error:
                problem = f"no answer yet ({type(error).__name__})"
            if not problem:
                return
            if time.monotonic() > deadline:
                raise StackError(f"not ready after {self.timeout_seconds:.0f} s: {problem}")
            time.sleep(POLL_SECONDS)

    # ============= Start and stop =============

    def start(self) -> None:
        """Remove whatever an interrupted recording left, start everything from the beginning, and
        index the runbooks."""
        for name in SHARED_DIRS_LIST:
            (REPO_ROOT / name).mkdir(parents=True, exist_ok=True)
        WEBHOOK_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        WEBHOOK_TOKEN_PATH.write_text(os.environ["WEBHOOK_TOKEN"])
        # Alertmanager runs as another user and has to read it
        WEBHOOK_TOKEN_PATH.chmod(0o644)

        self.compose(*DOWN_COMMAND_LIST)
        self.say("building the images, several minutes the first time")
        self.compose("build", *BUILT_SERVICES_LIST)
        self.say("starting the sandbox")
        stand_in_list = [STAND_IN_SERVICE] if self.o_rehearsal else []
        self.compose("up", "--detach", "--no-build", *SANDBOX_SERVICES_LIST, *stand_in_list)
        self.wait_until_ready(self.missing_from_sandbox)
        self.say("starting the agent")
        self.compose("up", "--detach", "--no-build", *AGENT_SERVICES_LIST)
        self.wait_until_ready(self.missing_from_agent)
        self.compose("exec", "-T", "incidentpilot", "python", "scripts/index_runbooks.py")

    def stop(self) -> None:
        """Keep the memory use and the logs of the containers, then remove them and their
        volumes."""
        self.say("stopping the sandbox")
        for arguments in (
            ["stats", "--no-stream"],
            ["logs", "--no-color", "--tail", "2000"],
            DOWN_COMMAND_LIST,
        ):
            try:
                self.compose(*arguments)
            except (StackError, OSError) as error:
                self.say(str(error))

    def restart(self) -> None:
        """One-line helper for a clean start after an incident failed."""
        self.stop()
        self.start()
