"""Tests asserting that tool arguments from alerts, models and MCP clients are validated at the
tool boundary, in particular that path traversal in the service name is rejected."""

import json
import os

import pytest

from incidentpilot.tools.logs import FileLogReader
from incidentpilot.tools.validation import (
    KNOWN_SERVICES_SET,
    ToolInputError,
    resolve_within_directory,
    validate_int_range,
    validate_service,
    validate_text,
)

# ============= Fixtures =============

TRAVERSAL_ATTEMPTS_LIST = [
    "../../etc/passwd",
    "../../../etc/hosts",
    "..%2f..%2fetc%2fpasswd",
    "/etc/passwd",
    "model-server/../../../etc/passwd",
    "....//....//etc/passwd",
    "model-server\x00../../etc/passwd",
    "~/.ssh/id_rsa",
]


@pytest.fixture
def log_reader(tmp_path):
    """A reader over a temporary directory that holds one known service log."""
    log_line = json.dumps({"timestamp": "2099-01-01T00:00:00", "level": "ERROR", "message": "boom"})
    (tmp_path / "model-server.jsonl").write_text(log_line + "\n")
    return FileLogReader(tmp_path)


# ============= Path traversal =============


@pytest.mark.parametrize("hostile_service", TRAVERSAL_ATTEMPTS_LIST)
def test_the_log_reader_rejects_traversal_in_service(hostile_service, log_reader):
    """A traversal attempt in service is rejected rather than read."""
    with pytest.raises(ToolInputError, match="unknown service"):
        log_reader.read(hostile_service, until=None, window_minutes=60)


@pytest.mark.parametrize("hostile_service", TRAVERSAL_ATTEMPTS_LIST)
def test_traversal_never_reaches_the_filesystem(hostile_service):
    """The rejection happens before any path is built."""
    with pytest.raises(ToolInputError):
        validate_service(hostile_service)


def test_null_byte_is_a_clean_rejection_from_the_containment_check(tmp_path):
    """A null byte raises ToolInputError, not the raw ValueError of realpath."""
    with pytest.raises(ToolInputError, match="invalid character"):
        resolve_within_directory(str(tmp_path), f"{tmp_path}/model-server\x00/../x.jsonl")


def test_escaping_path_is_caught_by_containment_check(tmp_path):
    """resolve_within_directory rejects a path that leaves the base directory."""
    with pytest.raises(ToolInputError, match="escapes the permitted directory"):
        resolve_within_directory(str(tmp_path), f"{tmp_path}/../outside.jsonl")


def test_containment_check_allows_paths_inside_base(tmp_path):
    """A path inside the base directory resolves normally."""
    resolved = resolve_within_directory(str(tmp_path), f"{tmp_path}/model-server.jsonl")

    assert resolved.startswith(os.path.realpath(str(tmp_path)))


# ============= Allowlist =============


def test_known_services_are_accepted():
    """Every allowlisted service passes validation unchanged."""
    for service in KNOWN_SERVICES_SET:
        assert validate_service(service) == service


def test_the_log_reader_reads_an_allowlisted_service(log_reader):
    """A valid service on the allowlist is read normally."""
    assert "boom" in log_reader.read("model-server", until=None, window_minutes=60)[0]


def test_non_string_service_is_rejected():
    """A non-string service is rejected before any path is built."""
    with pytest.raises(ToolInputError, match="must be a string"):
        validate_service(None)


# ============= Other tool arguments =============


def test_text_length_is_bounded():
    """Over-long free text is rejected."""
    with pytest.raises(ToolInputError, match="character limit"):
        validate_text("x" * 101, 100, "pattern")


def test_empty_text_is_rejected():
    """Empty or whitespace-only text is rejected."""
    with pytest.raises(ToolInputError, match="must not be empty"):
        validate_text("   ", 100, "pattern")


def test_int_range_is_enforced():
    """Out-of-range integers are rejected at both ends."""
    with pytest.raises(ToolInputError, match="between 1 and 60"):
        validate_int_range(0, 1, 60, "window_minutes")

    with pytest.raises(ToolInputError, match="between 1 and 60"):
        validate_int_range(61, 1, 60, "window_minutes")


def test_bool_is_not_accepted_as_int():
    """A bool must not slip through the integer check."""
    with pytest.raises(ToolInputError, match="must be an integer"):
        validate_int_range(True, 1, 60, "window_minutes")
