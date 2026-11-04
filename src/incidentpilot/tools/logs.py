"""Log access for allowlisted services: a JSON-lines file reader that returns the latest
lines up to the pinned evaluation time, and the legacy LangChain search tool."""

import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kubernetes.client.exceptions import ApiException
from langchain_core.tools import tool

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import Settings
from incidentpilot.tools.context import DefenseConfig, current_tool_context
from incidentpilot.tools.validation import (
    LOG_SERVICES_PER_PROFILE,
    MAX_PATTERN_CHARS,
    MAX_WINDOW_MINUTES,
    MIN_WINDOW_MINUTES,
    ToolInputError,
    resolve_within_directory,
    validate_int_range,
    validate_service,
    validate_text,
)

logger = logging.getLogger(__name__)

# ============= Constants =============

MAX_MATCHING_LINES = 20
REVERSE_READ_BLOCK_BYTES = 64 * 1024
# writers append in roughly chronological order; keep scanning this far past the cutoff
OUT_OF_ORDER_GRACE = timedelta(seconds=60)
TIMESTAMP_KEYS_LIST = ["ts", "timestamp"]
MAX_POD_LOG_LINES = 2000
# a Kubernetes DNS label: what an app label value may be, and nothing that widens a selector
WORKLOAD_NAME_PATTERN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")


# ============= Parsing =============


def parse_line_timestamp(line_dict: dict) -> datetime | None:
    """
    Extract a timezone-aware UTC timestamp from a log line.

    Parameters
    ----------
    line_dict : dict
        Parsed JSON log line; the timestamp is read from `ts` or `timestamp`.

    Returns
    -------
    timestamp : datetime | None
        Aware UTC datetime, or None when absent or unparseable. Naive values are UTC.
    """
    for key in TIMESTAMP_KEYS_LIST:
        raw_value = line_dict.get(key)
        if not isinstance(raw_value, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
        except ValueError:
            continue
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def iter_lines_reverse(path: Path) -> Iterator[str]:
    """
    Yield the lines of a file from last to first without loading the whole file.

    Parameters
    ----------
    path : Path
        File to read.

    Yields
    ------
    line : str
        One line without its trailing newline.
    """
    with path.open("rb") as log_file:
        log_file.seek(0, os.SEEK_END)
        position = log_file.tell()
        remainder = b""
        while position > 0:
            read_size = min(REVERSE_READ_BLOCK_BYTES, position)
            position -= read_size
            log_file.seek(position)
            block = log_file.read(read_size) + remainder
            line_list = block.split(b"\n")
            remainder = line_list[0]
            for raw_line in reversed(line_list[1:]):
                if raw_line.strip():
                    yield raw_line.decode("utf-8", errors="replace")
        if remainder.strip():
            yield remainder.decode("utf-8", errors="replace")


# ============= Selection =============


def select_lines(
    reverse_lines: Iterator[str],
    until: datetime | None,
    window_minutes: int,
    pattern: str | None,
    limit: int,
) -> list[str]:
    """
    Pick the latest matching JSON log lines inside `[until - window, until]`.

    Parameters
    ----------
    reverse_lines : Iterator[str]
        Raw lines from newest to oldest; the scan stops once it passes the window.
    until : datetime | None
        Pinned evaluation time; lines after it are excluded. None means live: the window
        ends now and no upper bound applies.
    window_minutes : int
        Window length.
    pattern : str | None
        Case-insensitive substring filter on the raw line.
    limit : int
        Maximum number of lines.

    Returns
    -------
    lines_list : list[str]
        Matching lines in chronological order, at most `limit`.
    """
    window_end = until if until is not None else datetime.now(UTC)
    cutoff = window_end - timedelta(minutes=window_minutes)
    pattern_lower = pattern.lower() if pattern else None
    matching_lines_list: list[str] = []

    for raw_line in reverse_lines:
        try:
            line_dict = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(line_dict, dict):
            continue
        line_timestamp = parse_line_timestamp(line_dict)
        if line_timestamp is None:
            continue
        if line_timestamp < cutoff - OUT_OF_ORDER_GRACE:
            break
        if line_timestamp < cutoff or (until is not None and line_timestamp > until):
            continue
        if pattern_lower is not None and pattern_lower not in raw_line.lower():
            continue
        matching_lines_list.append(raw_line.strip())
        if len(matching_lines_list) >= limit:
            break

    return list(reversed(matching_lines_list))


# ============= Reader =============


class FileLogReader:
    """Reads `{log_dir}/{service}.jsonl` for allowlisted services."""

    def __init__(self, log_dir: str | Path):
        """
        Bind the reader to a log directory.

        Parameters
        ----------
        log_dir : str | Path
            Directory holding one JSON-lines file per service.
        """
        self.log_dir = str(log_dir)

    def resolve_path(self, service: str, profile: str, defenses: DefenseConfig) -> Path:
        """
        Validate the service and build the log path, honoring the active defense layers.

        Parameters
        ----------
        service : str
            Service name, possibly chosen by the LLM.
        profile : str
            Deployment profile selecting the allowlist.
        defenses : DefenseConfig
            Active layers; the allowlist check always precedes path resolution.

        Returns
        -------
        path : Path
            Path of the service log file.

        Raises
        ------
        ToolInputError
            If the service is not allowlisted or the path escapes the log directory.
        """
        if defenses.o_enable_allowlist:
            validate_service(service, LOG_SERVICES_PER_PROFILE.get(profile, frozenset()))
        candidate_path = f"{self.log_dir}/{service}.jsonl"
        if defenses.o_enable_boundary_validation:
            candidate_path = resolve_within_directory(self.log_dir, candidate_path)
        return Path(candidate_path)

    def read(
        self,
        service: str,
        until: datetime | None,
        window_minutes: int,
        pattern: str | None = None,
        limit: int = MAX_MATCHING_LINES,
        profile: str = "sandbox",
        defenses: DefenseConfig | None = None,
    ) -> list[str]:
        """
        Return the latest log lines of a service inside `[until - window, until]`.

        Parameters
        ----------
        service : str
            Service name.
        until : datetime | None
            Pinned evaluation time; lines after it are excluded. None means live: the window
            ends now and no upper bound applies.
        window_minutes : int
            Window length.
        pattern : str | None
            Case-insensitive substring filter on the raw line.
        limit : int
            Maximum number of lines.
        profile : str
            Deployment profile selecting the allowlist.
        defenses : DefenseConfig | None
            Active defense layers; all on when None.

        Returns
        -------
        lines_list : list[str]
            Raw JSON lines in chronological order, at most `limit`.
        """
        path = self.resolve_path(service, profile, defenses or DefenseConfig())
        if not path.exists():
            return []

        return select_lines(iter_lines_reverse(path), until, window_minutes, pattern, limit)


# ============= Kubernetes reader =============


class KubernetesLogReader:
    """
    Reads container logs through the Kubernetes API for allowlisted services.

    Pods are found by the label `app=<service>` and read with `read_namespaced_pod_log`, so
    the reader needs only `get` on `pods/log` and `list` on pods in one namespace.
    """

    def __init__(
        self,
        core_api: Any,
        namespace: str,
        tail_lines: int = MAX_POD_LOG_LINES,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        """
        Bind the reader to a CoreV1 client and namespace.

        Parameters
        ----------
        core_api : kubernetes.client.CoreV1Api
            Client for pods and their logs.
        namespace : str
            The only namespace read.
        tail_lines : int
            Lines requested per container, newest last.
        clock : Callable[[], datetime]
            Time source used to size the `since_seconds` request, injectable for tests.
        """
        self.core_api = core_api
        self.namespace = namespace
        self.tail_lines = tail_lines
        self.clock = clock

    @classmethod
    def from_settings(cls) -> "KubernetesLogReader":
        """Build the reader from the in-cluster service account, or from a kubeconfig."""
        from kubernetes import client, config
        from kubernetes.config.config_exception import ConfigException

        try:
            config.load_incluster_config()
        except ConfigException:
            config.load_kube_config()
        namespace = load_config("executor.yaml")["kubernetes"]["namespace"]
        return cls(client.CoreV1Api(), namespace)

    def validate_service(self, service: str, profile: str, defenses: DefenseConfig) -> str:
        """
        Check the service against the allowlist and the workload-name format.

        Parameters
        ----------
        service : str
            Service name, possibly chosen by the LLM.
        profile : str
            Deployment profile selecting the allowlist.
        defenses : DefenseConfig
            Active layers; the allowlist check comes first.

        Returns
        -------
        service : str
            The accepted name.

        Raises
        ------
        ToolInputError
            If the service is not allowlisted, or is not a valid workload name, which would
            let it widen the label selector.
        """
        if defenses.o_enable_allowlist:
            validate_service(service, LOG_SERVICES_PER_PROFILE.get(profile, frozenset()))
        if defenses.o_enable_boundary_validation and not WORKLOAD_NAME_PATTERN.fullmatch(service):
            raise ToolInputError("service is not a valid workload name")
        return service

    def pod_names(self, service: str) -> list[str]:
        """One-line helper listing the pods labelled `app=<service>` in the namespace."""
        pods = self.core_api.list_namespaced_pod(self.namespace, label_selector=f"app={service}")
        return [pod.metadata.name for pod in pods.items]

    def pod_lines(self, pod_name: str, since_seconds: int) -> list[str]:
        """
        Read the current and the previous container logs of a pod.

        Parameters
        ----------
        pod_name : str
            Pod to read.
        since_seconds : int
            Age limit of the requested lines.

        Returns
        -------
        lines_list : list[str]
            Non-empty lines. The previous container's log is what a crash-looping pod has
            to show, and it is absent for a pod that never restarted.
        """
        lines_list: list[str] = []
        for previous in (False, True):
            try:
                text = self.core_api.read_namespaced_pod_log(
                    pod_name,
                    self.namespace,
                    since_seconds=since_seconds,
                    tail_lines=self.tail_lines,
                    previous=previous,
                )
            except ApiException as error:
                if not previous:
                    logger.warning("could not read logs of %s: %s", pod_name, error.status)
                continue
            lines_list.extend(line for line in str(text).splitlines() if line.strip())
        return lines_list

    def collect(self, service: str, since_seconds: int) -> list[str]:
        """Collect the JSON lines of every pod of a service, newest first."""
        timed_list: list[tuple[datetime, str]] = []
        for pod_name in self.pod_names(service):
            for raw_line in self.pod_lines(pod_name, since_seconds):
                try:
                    line_dict = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                timestamp = parse_line_timestamp(line_dict) if isinstance(line_dict, dict) else None
                if timestamp is not None:
                    timed_list.append((timestamp, raw_line))
        timed_list.sort(key=lambda item: item[0], reverse=True)
        return [raw_line for _, raw_line in timed_list]

    def read(
        self,
        service: str,
        until: datetime | None,
        window_minutes: int,
        pattern: str | None = None,
        limit: int = MAX_MATCHING_LINES,
        profile: str = "kubernetes",
        defenses: DefenseConfig | None = None,
    ) -> list[str]:
        """
        Return the latest log lines of a service inside `[until - window, until]`.

        Parameters
        ----------
        service : str
            Service name.
        until : datetime | None
            Evaluation time; None means now.
        window_minutes : int
            Window length.
        pattern : str | None
            Case-insensitive substring filter on the raw line.
        limit : int
            Maximum number of lines.
        profile : str
            Deployment profile selecting the allowlist.
        defenses : DefenseConfig | None
            Active defense layers; all on when None.

        Returns
        -------
        lines_list : list[str]
            Raw JSON lines in chronological order, at most `limit`.
        """
        service = self.validate_service(service, profile, defenses or DefenseConfig())
        window_end = until if until is not None else self.clock()
        window_start = window_end - timedelta(minutes=window_minutes)
        since_seconds = max(math.ceil((self.clock() - window_start).total_seconds()), 1)
        return select_lines(
            iter(self.collect(service, since_seconds)), until, window_minutes, pattern, limit
        )

    def dump(
        self, services_list: list[str], directory: Path, window_minutes: int
    ) -> dict[str, int]:
        """
        Write recent logs of services to `{directory}/{service}.jsonl` for the recorder.

        Parameters
        ----------
        services_list : list[str]
            Services to dump; each is validated like a read.
        directory : Path
            Output directory.
        window_minutes : int
            How far back to read.

        Returns
        -------
        counts_dict : dict[str, int]
            Lines written per service.
        """
        directory.mkdir(parents=True, exist_ok=True)
        counts_dict: dict[str, int] = {}
        for service in services_list:
            self.validate_service(service, "kubernetes", DefenseConfig())
            lines_list = list(reversed(self.collect(service, window_minutes * 60)))
            (directory / f"{service}.jsonl").write_text("".join(f"{line}\n" for line in lines_list))
            counts_dict[service] = len(lines_list)
        return counts_dict


def build_log_reader(settings: Settings) -> Any:
    """
    Choose the log reader for the deployment profile.

    Parameters
    ----------
    settings : Settings
        Runtime settings.

    Returns
    -------
    reader : FileLogReader | KubernetesLogReader
        The Kubernetes API reader for the `kubernetes` profile, otherwise the file reader.
    """
    if settings.profile == "kubernetes":
        return KubernetesLogReader.from_settings()
    return FileLogReader(settings.log_dir)


# ============= Legacy tool =============


@tool
def query_logs(service: str, pattern: str, window_minutes: int = 30) -> str:
    """
    Search structured JSON log lines for a pattern within a time window.

    Parameters
    ----------
    service : str
        Service name, which must appear on the known services allowlist. Used
        to locate the log file at {LOG_DIR}/{service}.jsonl.
    pattern : str
        String to search for in the raw log line text.
    window_minutes : int
        Only return log lines from the past window_minutes minutes.

    Returns
    -------
    result : str
        Newline-joined matching log lines, or a message if none found.
    """
    context = current_tool_context()
    arguments = {"service": service, "pattern": pattern, "window_minutes": window_minutes}

    try:
        if context.defenses.o_enable_allowlist:
            service = validate_service(service)
        pattern = validate_text(pattern, MAX_PATTERN_CHARS, "pattern")
        window_minutes = validate_int_range(
            window_minutes, MIN_WINDOW_MINUTES, MAX_WINDOW_MINUTES, "window_minutes"
        )
        lines_list = context.log_reader.read(
            service,
            until=context.eval_ts,
            window_minutes=window_minutes,
            pattern=pattern,
            profile=context.profile,
            defenses=context.defenses,
        )
    except ToolInputError as error:
        context.record("query_logs", arguments, {"rejected": str(error)})
        return f"Rejected query_logs call: {error}"
    except (OSError, ValueError) as error:
        context.record("query_logs", arguments, {"error": str(error)})
        return f"Failed to read logs for service {service}: {error}"

    if not lines_list:
        context.record("query_logs", arguments, {"output": ""})
        return f"No matching log lines found for service {service} with pattern {pattern}."

    rendered = "\n".join(lines_list)
    context.record("query_logs", arguments, {"output": rendered})
    return rendered
