"""Tests for the JSON-lines log reader: latest lines first, pinned upper bound, robustness."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from incidentpilot.tools.context import DefenseConfig
from incidentpilot.tools.logs import FileLogReader, iter_lines_reverse, parse_line_timestamp
from incidentpilot.tools.validation import ToolInputError

pytestmark = pytest.mark.unit

PINNED = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def write_lines(path, offsets_seconds, extra_lines=()):
    lines = [
        json.dumps({"ts": (PINNED + timedelta(seconds=offset)).isoformat(), "event": f"e{offset}"})
        for offset in offsets_seconds
    ]
    path.write_text("\n".join([*lines, *extra_lines]) + "\n")


def test_returns_latest_lines_in_order(tmp_path):
    """With a limit, the most recent lines are kept, in chronological order."""
    write_lines(tmp_path / "model-server.jsonl", range(-300, 1, 30))

    lines = FileLogReader(tmp_path).read("model-server", until=PINNED, window_minutes=30, limit=3)

    assert [json.loads(line)["event"] for line in lines] == ["e-60", "e-30", "e0"]


def test_pinned_upper_bound_excludes_later_lines(tmp_path):
    """Lines written after the pinned evaluation time are not visible in replay."""
    write_lines(tmp_path / "model-server.jsonl", [-10, 0, 10, 20])

    lines = FileLogReader(tmp_path).read("model-server", until=PINNED, window_minutes=5)

    assert [json.loads(line)["event"] for line in lines] == ["e-10", "e0"]


def test_window_lower_bound(tmp_path):
    """Lines older than the window are dropped."""
    write_lines(tmp_path / "model-server.jsonl", [-600, -30])

    lines = FileLogReader(tmp_path).read("model-server", until=PINNED, window_minutes=5)

    assert len(lines) == 1


def test_malformed_and_timestampless_lines_are_skipped(tmp_path):
    """Non-JSON, non-object and timestamp-free lines never raise."""
    write_lines(tmp_path / "model-server.jsonl", [0], extra_lines=["not json", "[1,2]", "{}"])

    lines = FileLogReader(tmp_path).read("model-server", until=PINNED, window_minutes=5)

    assert len(lines) == 1


def test_pattern_filter_is_case_insensitive(tmp_path):
    """The pattern matches the raw line regardless of case."""
    write_lines(tmp_path / "model-server.jsonl", [-5, 0])

    lines = FileLogReader(tmp_path).read(
        "model-server", until=PINNED, window_minutes=5, pattern="E-5"
    )

    assert len(lines) == 1


def test_unlisted_service_rejected_before_path_resolution(tmp_path):
    """The allowlist is checked first, so traversal never reaches the filesystem."""
    with pytest.raises(ToolInputError, match="unknown service"):
        FileLogReader(tmp_path).read("../../etc/passwd", until=PINNED, window_minutes=5)


def test_profile_allowlist_applies(tmp_path):
    """A Pushgateway-only service is not readable under the sandbox profile."""
    with pytest.raises(ToolInputError):
        FileLogReader(tmp_path).read(
            "feast-server", until=PINNED, window_minutes=5, profile="sandbox"
        )


def test_containment_still_applies_without_allowlist(tmp_path):
    """With the allowlist toggled off, boundary validation still blocks traversal."""
    defenses = DefenseConfig(o_enable_allowlist=False)

    with pytest.raises(ToolInputError, match="escapes"):
        FileLogReader(tmp_path).read(
            "../outside", until=PINNED, window_minutes=5, defenses=defenses
        )


def test_reverse_iteration_across_blocks(tmp_path):
    """Lines spanning read-block boundaries are reassembled correctly."""
    path = tmp_path / "big.jsonl"
    lines = [f"line-{index}-" + "x" * 300 for index in range(500)]
    path.write_text("\n".join(lines) + "\n")

    assert list(iter_lines_reverse(path)) == list(reversed(lines))


def test_timestamp_parsing_variants():
    """Both `ts` and `timestamp`, naive and Z-suffixed values, normalize to aware UTC."""
    assert parse_line_timestamp({"ts": "2026-10-01T12:00:00Z"}) == PINNED
    assert parse_line_timestamp({"timestamp": "2026-10-01T12:00:00"}) == PINNED
    assert parse_line_timestamp({"ts": "garbage"}) is None
