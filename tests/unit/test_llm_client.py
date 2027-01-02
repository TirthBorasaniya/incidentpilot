"""Tests for the caching LLM client, its structured-output repair loop and its limits."""

import time
from functools import partial

import groq
import httpx
import pytest
from pydantic import BaseModel

from incidentpilot.common import llm_client
from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import (
    LLMBadRequestError,
    LLMCacheMissError,
    LLMClient,
    LLMRateLimitError,
    LLMUnavailableError,
)
from incidentpilot.common.pacing import RequestPacer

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


# ============= Limits of the provider =============

ANSWER_DICT = {
    "id": "r",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    """The real Groq library on a fake connection: a client, its requests, and what it slept."""
    answers_list: list[httpx.Response | Exception] = []
    requests_list: list[httpx.Request] = []
    slept_list: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests_list.append(request)
        response = answers_list.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    connection = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(llm_client.groq, "Groq", partial(groq.Groq, http_client=connection))
    monkeypatch.setattr(llm_client.time, "sleep", slept_list.append)
    client = LLMClient("key", DiskCache(tmp_path), pacer=RequestPacer(sleep=slept_list.append))
    return client, answers_list, requests_list, slept_list


def refusal(status_code: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status_code, json={"error": {"message": "limit"}}, headers=headers)


def test_a_short_limit_is_waited_out_and_not_counted_as_response_time(provider):
    """The wait is the one that the provider names, and the model is not blamed for it."""
    client, answers_list, requests_list, slept_list = provider
    answers_list += [refusal(429, {"retry-after": "7"}), httpx.Response(200, json=ANSWER_DICT)]

    response = client.chat("m", [{"role": "user", "content": "hi"}])

    assert response.content == "ok" and len(requests_list) == 2
    assert slept_list == [7.0]
    assert client.stats.provider_seconds < 5


def test_a_used_up_daily_limit_is_reported_after_one_request(provider):
    """A long wait is not tried again, because every attempt could count against the limit."""
    client, answers_list, requests_list, slept_list = provider
    answers_list += [refusal(429, {"retry-after": "864"}), httpx.Response(200, json=ANSWER_DICT)]

    with pytest.raises(LLMRateLimitError) as caught:
        client.chat("m", [{"role": "user", "content": "hi"}])

    assert caught.value.retry_after_seconds == 864
    assert len(requests_list) == 1 and slept_list == []


def test_a_request_too_large_for_the_plan_is_rejected_and_not_cached(provider):
    """The agent falls back as for any rejected request, and a larger plan gets its chance."""
    client, answers_list, requests_list, _ = provider
    answers_list += [refusal(413), httpx.Response(200, json=ANSWER_DICT)]
    messages = [{"role": "user", "content": "hi"}]

    with pytest.raises(LLMBadRequestError, match="^request too large for the plan$"):
        client.chat("m", messages)

    assert client.chat("m", messages).content == "ok" and len(requests_list) == 2


@pytest.mark.parametrize(
    ("last_answer", "o_unavailable"),
    [(refusal(500), False), (httpx.ConnectError("connection refused"), True)],
)
def test_a_provider_that_cannot_be_reached_has_an_error_of_its_own(
    provider, last_answer, o_unavailable
):
    """A caller can tell a dead connection from one request that the provider keeps failing."""
    client, answers_list, requests_list, _ = provider
    answers_list += [refusal(500) for _ in range(llm_client.MAX_TRANSIENT_RETRIES - 1)]
    answers_list.append(last_answer)

    with pytest.raises(RuntimeError) as caught:
        client.chat("m", [{"role": "user", "content": "hi"}])

    assert isinstance(caught.value, LLMUnavailableError) is o_unavailable
    assert len(requests_list) == llm_client.MAX_TRANSIENT_RETRIES


def test_the_client_waits_until_the_minute_has_room(provider):
    """After a response that leaves 1,000 of 8,000 tokens, a request for 2,000 waits for the rest to
    grow back instead of being refused."""
    client, answers_list, requests_list, slept_list = provider
    headers = {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "1000"}
    answers_list += [httpx.Response(200, json=ANSWER_DICT, headers=headers) for _ in range(2)]
    now = [0.0]
    client._pacer.clock = lambda: now[0]
    client._pacer.sleep = lambda seconds: (
        slept_list.append(seconds),
        now.__setitem__(0, now[0] + seconds),
    )

    client.chat("m", [{"role": "user", "content": "a" * 300}], max_tokens=1900)
    client.chat("m", [{"role": "user", "content": "b" * 300}], max_tokens=1900)

    assert len(requests_list) == 2
    assert slept_list == pytest.approx([7.5])


# ============= Pacing =============


@pytest.mark.parametrize(
    ("tokens", "expected_seconds"), [(1000, 0.0), (4000, 22.5), (8000, 52.5), (50_000, 52.5)]
)
def test_the_wait_follows_what_is_missing(tokens, expected_seconds):
    """What is left grows back evenly, and a request above the limit waits for a full minute."""
    now, slept_list = [100.0], []

    def sleep(seconds: float) -> None:
        slept_list.append(seconds)
        now[0] += seconds

    pacer = RequestPacer(clock=lambda: now[0], sleep=sleep)
    pacer.wait("m", 1e9)
    pacer.read("m", {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "1000"})
    pacer.read("m", {"x-ratelimit-limit-tokens": "8000"})
    pacer.wait("another model", 1e9)

    pacer.wait("m", tokens)

    assert sum(slept_list) == pytest.approx(expected_seconds)
