"""Checks what an unattended recording needs before anything is started, so that it does not fail an
hour later. Every check says what it found or what to do."""

import json
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import groq

from incidentpilot.common.models import max_completion_tokens, node_model, reasoning_effort
from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.eval.recording_stack import PROJECT

# ============= Constants =============

OK = "ok"
NOTE = "note"  # worth knowing, the recording can start
MISSING = "missing"  # the recording cannot start
KEY_PAGE = "https://console.groq.com/keys"
KEY_PLACEHOLDER = "your_groq_api_key_here"
# the tag `!reset` in sandbox/compose.recording.yml
MIN_COMPOSE_VERSION = (2, 24, 4)
# Docker reports the memory that is left after the virtual machine has taken its own share
REPORTED_MEMORY_SHARE = 0.85
COMMAND_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Check:
    """One thing that a recording needs: its name, `ok`, `note` or `missing`, and a sentence."""

    name: str
    level: str
    text: str


def command_output(*command: str) -> str | None:
    """One-line helper returning what a command prints, or None when it fails or does not exist."""
    try:
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


# ============= Checks =============


def check_code() -> Check:
    """The results name the commit, so it has to hold the code that runs."""
    changed = command_output(
        "git", "status", "--porcelain", "--untracked-files=no", "--", ".", ":!results", ":!docs"
    )
    if changed is None:
        return Check("Code", NOTE, "this is no git checkout, so the results cannot name a commit")
    if changed:
        names = ", ".join(line.split(maxsplit=1)[1] for line in changed.splitlines())
        return Check("Code", MISSING, f"commit these changes first: {names}")
    return Check("Code", OK, f"commit {command_output('git', 'rev-parse', '--short', 'HEAD')}")


def check_model(api_key: str, requests_needed: int) -> Check:
    """
    Ask the agent's model for one short JSON reply with the agent's own settings.

    Parameters
    ----------
    api_key : str
        Groq API key, empty when there is none.
    requests_needed : int
        Requests that the recording is expected to make.

    Returns
    -------
    check : Check
        The limits that the answer names, or what is wrong. Uses one request.
    """
    name = "Groq"
    if not api_key or api_key == KEY_PLACEHOLDER:
        text = f"create a free key at {KEY_PAGE} and put the line GROQ_API_KEY=<key> into .env"
        return Check(name, MISSING, text)
    model = node_model("diagnose")
    request_dict: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": 'Reply with the JSON object {"ready": true}.'}],
        "max_completion_tokens": max_completion_tokens(),
        "response_format": {"type": "json_object"},
        "temperature": 0.0,
    }
    if effort := reasoning_effort(model):
        request_dict["reasoning_effort"] = effort
    client = groq.Groq(api_key=api_key, max_retries=0)
    try:
        response = client.chat.completions.with_raw_response.create(**request_dict)
        json.loads(response.parse().choices[0].message.content or "")
    except groq.AuthenticationError:
        return Check(name, MISSING, f"the key in .env is not valid; create one at {KEY_PAGE}")
    except groq.RateLimitError as error:
        wait_minutes = float(error.response.headers.get("retry-after") or 0) / 60
        text = f"the limit of {model} is used up; try again in {wait_minutes:.0f} minutes"
        return Check(name, MISSING, text)
    except groq.APIConnectionError:
        return Check(name, MISSING, "no connection to api.groq.com")
    except groq.APIStatusError as error:
        return Check(name, MISSING, f"{model} gives no answer: {error}")
    except json.JSONDecodeError:
        return Check(name, MISSING, f"{model} answers, but not with JSON; start again")
    left = response.headers.get("x-ratelimit-remaining-requests")
    limit = response.headers.get("x-ratelimit-limit-requests")
    tokens = response.headers.get("x-ratelimit-limit-tokens")
    if left is None:
        return Check(name, OK, f"{model} answers and names no limits")
    text = f"{model} answers; {left} of {limit} requests left, {tokens} tokens a minute"
    if int(left) < requests_needed:
        text += f". About {requests_needed} are needed, so the recording will have to wait"
        return Check(name, NOTE, text)
    return Check(name, OK, text)


def check_docker(memory_gb: float) -> Check:
    """
    Docker has to run, with a recent Compose and enough memory.

    Parameters
    ----------
    memory_gb : float
        Memory that Docker needs, as it is set in Docker Desktop.

    Returns
    -------
    check : Check
        Versions and memory, or what to do.
    """
    name = "Docker"
    if shutil.which("docker") is None:
        return Check(name, MISSING, "install Docker Desktop")
    info = json.loads(command_output("docker", "info", "--format", "{{json .}}") or "{}")
    if not info.get("ServerVersion"):
        return Check(name, MISSING, "start Docker Desktop and wait until it runs")
    compose = command_output("docker", "compose", "version", "--short") or ""
    version = tuple(int(part) for part in re.findall(r"\d+", compose)[:3])
    if version < MIN_COMPOSE_VERSION:
        needed = ".".join(str(part) for part in MIN_COMPOSE_VERSION)
        found = f"has version {compose}" if compose else "is missing"
        return Check(name, MISSING, f"update Docker: Compose {found}, {needed} is needed")
    found_gb = info.get("MemTotal", 0) / 2**30
    if found_gb < memory_gb * REPORTED_MEMORY_SHARE:
        text = (
            f"give Docker {memory_gb:.0f} GB instead of {found_gb:.1f} GB: Docker Desktop, "
            "Settings, VM resources, Memory limit"
        )
        return Check(name, MISSING, text)
    text = f"version {info['ServerVersion']}, Compose {compose}, {found_gb:.1f} GB of memory"
    return Check(name, OK, text)


def check_disk(needed_gb: float) -> Check:
    """One-line helper: images, recordings and logs need room."""
    free_gb = shutil.disk_usage(REPO_ROOT).free / 1e9
    if free_gb < needed_gb:
        return Check("Disk", MISSING, f"free {needed_gb - free_gb:.0f} GB, {free_gb:.0f} are left")
    return Check("Disk", OK, f"{free_gb:.0f} GB free")


def check_ports(ports_list: list[int]) -> Check:
    """
    The services are published on fixed local ports.

    Parameters
    ----------
    ports_list : list[int]
        Ports that the recording publishes.

    Returns
    -------
    check : Check
        Ports that something else uses, if any. An interrupted recording does not count, because
        the next one replaces it.
    """
    own_filter = f"label=com.docker.compose.project={PROJECT}"
    if command_output("docker", "ps", "--quiet", "--filter", own_filter):
        return Check("Ports", OK, "used by an interrupted recording, which will be replaced")
    used_list = []
    for port in ports_list:
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                used_list.append(str(port))
    if used_list:
        ports = " and ".join(used_list)
        text = f"stop what uses port {ports}; for a sandbox of this project: make sandbox-down"
        return Check("Ports", MISSING, text)
    return Check("Ports", OK, "free")


def check_power() -> Check:
    """One-line helper: a Mac on its battery may not last until the end."""
    source = command_output("pmset", "-g", "batt")
    if source is not None and "AC Power" not in source:
        return Check("Power", NOTE, "connect the charger and leave the lid open")
    return Check("Power", OK, "connected; leave the lid open")


def run_checks(
    config_dict: dict, api_key: str, incidents_left: int, o_rehearsal: bool
) -> list[Check]:
    """
    Run every check, so that all that is missing is known at once.

    Parameters
    ----------
    config_dict : dict
        Parsed `configs/eval/recording.yaml`.
    api_key : str
        Groq API key, empty when there is none.
    incidents_left : int
        Incidents that are not recorded yet.
    o_rehearsal : bool
        Leave out what a rehearsal does not need: a committed state and the model.

    Returns
    -------
    checks_list : list[Check]
        One result per check.
    """
    requests_needed = incidents_left * config_dict["requests_per_incident"]
    checks: list[Callable[[], Check]] = [
        lambda: check_docker(config_dict["docker_memory_gb"]),
        lambda: check_disk(config_dict["free_disk_gb"]),
        lambda: check_ports(config_dict["ports"]),
    ]
    if not o_rehearsal:
        checks = [check_code, lambda: check_model(api_key, requests_needed), *checks]
    if sys.platform == "darwin":
        checks.append(check_power)
    return [check() for check in checks]
