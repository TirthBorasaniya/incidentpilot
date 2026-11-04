"""Tests for the SHA-256 keyed LLM cache."""

import pytest

from incidentpilot.common.cache import DiskCache, cache_key

pytestmark = pytest.mark.unit


def test_cache_key_is_stable_and_order_independent():
    """Dict key order does not change the key; a known input has a fixed digest length."""
    first = cache_key("m", [{"role": "user", "content": "x"}], {"a": 1, "b": 2})
    second = cache_key("m", [{"content": "x", "role": "user"}], {"b": 2, "a": 1})

    assert first == second
    assert len(first) == 64


def test_cache_key_changes_with_every_component():
    """Model, messages and parameters each change the key."""
    base = cache_key("m", [{"role": "user", "content": "x"}], {"temperature": 0})

    assert base != cache_key("n", [{"role": "user", "content": "x"}], {"temperature": 0})
    assert base != cache_key("m", [{"role": "user", "content": "y"}], {"temperature": 0})
    assert base != cache_key("m", [{"role": "user", "content": "x"}], {"temperature": 1})


def test_cache_key_known_value():
    """The key is a pure function of canonical JSON, so cached runs survive process restarts."""
    key = cache_key(
        "llama-3.1-8b-instant",
        [{"role": "user", "content": "ping"}],
        {"temperature": 0.0, "max_tokens": 16},
    )

    # pragma: allowlist nextline secret
    assert key == "1dece02f6401589ace676069f60459d392b924013628bef23a7d8cf3e03ef349"


def test_put_then_get_round_trips(tmp_path):
    """A stored value is returned unchanged."""
    cache = DiskCache(tmp_path)
    cache.put("ab" * 32, {"value": [1, 2]})

    assert cache.get("ab" * 32) == {"value": [1, 2]}


def test_run_from_scratch_ignores_existing_entries(tmp_path):
    """o_run_from_scratch reads nothing but still writes."""
    DiskCache(tmp_path).put("cd" * 32, {"value": 1})
    fresh_cache = DiskCache(tmp_path, o_run_from_scratch=True)

    assert fresh_cache.get("cd" * 32) is None


def test_corrupt_entry_is_a_miss(tmp_path):
    """A truncated file is treated as a miss, not an exception."""
    cache = DiskCache(tmp_path)
    key = "ef" * 32
    cache.put(key, {"value": 1})
    (tmp_path / key[:2] / f"{key}.json").write_text("{trunc")

    assert cache.get(key) is None
