"""Structured JSON logging: one object per line with ts, level, service, event and context ids."""

import json
import logging
import sys
from datetime import UTC, datetime

# ============= Constants =============

CONTEXT_FIELDS_LIST = ["event_id", "incident_id", "run_id", "request_id"]
RESERVED_RECORD_KEYS = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message"}


class JsonFormatter(logging.Formatter):
    """Render each record as one JSON object with ts, level, service, event and context ids."""

    def __init__(self, service: str):
        """
        Bind the formatter to a service name.

        Parameters
        ----------
        service : str
            Value of the `service` field on every line.
        """
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        """Serialize a log record, keeping any extra fields passed through `extra=`."""
        line_dict = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "event": record.getMessage(),
            "logger": record.name,
        }
        for key, value in vars(record).items():
            if key not in RESERVED_RECORD_KEYS and not key.startswith("_"):
                line_dict[key] = value
        if record.exc_info:
            line_dict["exception"] = self.formatException(record.exc_info)
        return json.dumps(line_dict, default=str)


def configure_logging(service: str, level: int = logging.INFO) -> None:
    """
    Route the root logger to stdout through the JSON formatter.

    Parameters
    ----------
    service : str
        Service name written on every line.
    level : int
        Root log level.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(level)
