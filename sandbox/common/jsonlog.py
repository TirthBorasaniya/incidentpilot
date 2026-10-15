"""JSON-lines logger writing to /var/log/sandbox/{service}.jsonl and stdout."""

import json
import os
import socket
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

# ============= Constants =============

DEFAULT_LOG_DIR = "/var/log/sandbox"


class ServiceLogger:
    """Append-only structured logger; each line is one JSON object under PIPE_BUF bytes."""

    def __init__(self, service: str, log_dir: str | None = None, o_stdout: bool = True):
        """
        Open the service log file.

        Parameters
        ----------
        service : str
            Service name; also the log file stem.
        log_dir : str | None
            Directory; `SANDBOX_LOG_DIR` or /var/log/sandbox when None.
        o_stdout : bool
            Mirror lines to stdout, which is where Kubernetes reads them.
        """
        self.service = service
        self.replica = socket.gethostname()
        self.o_stdout = o_stdout
        directory = Path(log_dir or os.environ.get("SANDBOX_LOG_DIR", DEFAULT_LOG_DIR))
        self.path: Path | None = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self.path = directory / f"{service}.jsonl"
        except OSError:
            self.path = None
        self._lock = threading.Lock()

    def log(self, level: str, event: str, **fields) -> None:
        """
        Write one line with `ts`, `level`, `service`, `replica`, `event` and extra fields.

        Parameters
        ----------
        level : str
            INFO, WARNING, or ERROR.
        event : str
            Human-readable event text.
        **fields
            Additional structured context.
        """
        line = json.dumps(
            {
                "ts": datetime.now(UTC).isoformat(),
                "level": level,
                "service": self.service,
                "replica": self.replica,
                "event": event,
                **fields,
            },
            default=str,
        )
        with self._lock:
            if self.path is not None:
                with self.path.open("a") as log_file:
                    log_file.write(line + "\n")
            if self.o_stdout:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()

    def info(self, event: str, **fields) -> None:
        """Write an INFO line."""
        self.log("INFO", event, **fields)

    def warning(self, event: str, **fields) -> None:
        """Write a WARNING line."""
        self.log("WARNING", event, **fields)

    def error(self, event: str, **fields) -> None:
        """Write an ERROR line."""
        self.log("ERROR", event, **fields)
