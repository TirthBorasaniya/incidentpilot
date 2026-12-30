"""Tests for the caching LLM client and its structured-output repair loop."""

import time

import pytest
from pydantic import BaseModel

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMBadRequestError, LLMCacheMissError, LLMClient

pytestmark = pytest.mark.unit


class Answer(BaseModel):
    category: str
    score: int


def test_second_identical_call_is_served_from_cache(make_llm):
    """The provider is called once; the repeat is a cache hit with identical content."""
    client, scripted = make_llm(["hello"])
    messages = [{"role": "user", "content": "hi"}]

    first = client.chat("m", messages)
    second = client.chat("m", messages)

    assert first.content == second.content == "hello"
    assert len(scripted.requests_list) == 1
    assert second.cached is True
    assert client.stats.cache_hits == 1


def test_offline_mode_raises_on_miss(make_llm):
    """Offline mode never calls the provider."""
    client, scripted = make_llm([])
    client.o_offline = True

    with pytest.raises(LLMCacheMissError):
        client.chat("m", [{"role": "user", "content": "hi"}])
    assert scripted.requests_list == []


def test_usage_is_accumulated_per_model(make_llm):
    """Token counts are summed per model."""
    client, _ = make_llm(["a", "b"])
    client.chat("m1", [{"role": "user", "content": "1"}])
    client.chat("m2", [{"role": "user", "content": "2"}])

    assert client.stats.prompt_tokens == 20
    assert client.stats.per_model_tokens["m1"] == {"prompt": 10, "completion": 5}


def test_structured_valid_first_attempt(make_llm):
    """A valid first reply needs no repair and counts no malformed output."""
    client, _ = make_llm([{"category": "capacity", "score": 3}])

    parsed, info = client.structured("m", [{"role": "user", "content": "q"}], Answer)

    assert parsed == Answer(category="capacity", score=3)
    assert info["attempts"] == 1
    assert client.stats.malformed_outputs == 0


def test_structured_repair_includes_the_validation_error(make_llm):
    """A malformed first reply triggers one retry whose prompt carries the error."""
    client, scripted = make_llm(['{"category": "capacity"}', {"category": "capacity", "score": 1}])

    parsed, info = client.structured("m", [{"role": "user", "content": "q"}], Answer)

    assert parsed is not None
    assert info["attempts"] == 2 and info["malformed_first"] is True
    retry_messages = scripted.requests_list[1]["messages"]
    assert "Validation error" in retry_messages[-1]["content"]
    assert "score" in retry_messages[-1]["content"]
    assert client.stats.malformed_outputs == 1


def test_structured_falls_back_after_second_failure(make_llm):
    """Two failures return None so the caller's deterministic fallback runs."""
    client, _ = make_llm(["not json", "still not json"])

    parsed, info = client.structured("m", [{"role": "user", "content": "q"}], Answer)

    assert parsed is None
    assert info["attempts"] == 2
    assert client.stats.fallbacks == 1


def test_semantic_validator_failure_is_repaired(make_llm):
    """A validator ValueError is treated like a schema error."""
    client, _ = make_llm([{"category": "bogus", "score": 1}, {"category": "capacity", "score": 1}])

    def only_capacity(answer: Answer) -> None:
        if answer.category != "capacity":
            raise ValueError("category must be capacity")

    parsed, info = client.structured(
        "m", [{"role": "user", "content": "q"}], Answer, validator=only_capacity
    )

    assert parsed.category == "capacity"
    assert "category must be capacity" in info["errors"][0]


def test_bad_request_is_cached_and_reraised(make_llm):
    """A provider rejection is cached so a rerun reproduces it without a network call."""
    import groq
    import httpx

    request = httpx.Request("POST", "https://api.groq.com")
    error = groq.BadRequestError(
        "tool_use_failed", response=httpx.Response(400, request=request), body=None
    )
    client, scripted = make_llm([error])
    messages = [{"role": "user", "content": "x"}]

    with pytest.raises(LLMBadRequestError):
        client.chat("m", messages)
    with pytest.raises(LLMBadRequestError):
        client.chat("m", messages)
    assert len(scripted.requests_list) == 1


def test_provider_time_is_stored_and_replayed_from_the_cache(tmp_path):
    """A cache hit reports the response time measured when the provider first answered."""

    def slow_completion(**request_kwargs):
        time.sleep(0.05)
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    messages = [{"role": "user", "content": "ping"}]
    first = LLMClient(None, DiskCache(tmp_path), completion_fn=slow_completion)
    first.chat("m", messages)
    second = LLMClient(None, DiskCache(tmp_path), completion_fn=slow_completion)
    second.chat("m", messages)

    assert first.stats.provider_seconds >= 0.05
    assert second.stats.cache_hits == 1
    assert second.stats.provider_seconds == first.stats.provider_seconds


def test_every_attempt_is_kept_with_its_request_reply_and_usage(make_llm):
    """The calls hold what was asked, what came back, what it used, and why it was repeated."""
    client, _ = make_llm(["not json", {"category": "capacity", "score": 3}])

    _, info = client.structured("m", [{"role": "user", "content": "q"}], Answer)
    first, second = info["calls"]

    assert first["reply"] == "not json" and "JSON" in first["error"]
    assert first["messages"][0]["content"].startswith("q")
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert second["messages"][-1]["role"] == "user" and "error" not in second
    assert [call["usage"]["prompt_tokens"] for call in info["calls"]] == [10, 10]
    assert all(call["seconds"] >= 0 and call["cached"] is False for call in info["calls"])
