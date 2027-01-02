"""Caching Groq chat client with structured-output validation, one repair retry, usage accounting
and pacing within the provider's limits, so evaluation reruns are free and deterministic."""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, TypeVar

import groq
from pydantic import BaseModel, ValidationError

from incidentpilot.common.cache import DiskCache, cache_key
from incidentpilot.common.pacing import RequestPacer

logger = logging.getLogger(__name__)

# ============= Constants =============

DEFAULT_TEMPERATURE = 0.0
DEFAULT_MAX_TOKENS = 1024
MAX_TRANSIENT_RETRIES = 5
RETRY_BACKOFF_SECONDS = 2.0
# a limit per minute never asks for more; a longer wait means that a daily limit is used up
MAX_LIMIT_WAIT_SECONDS = 120.0
UNNAMED_LIMIT_WAIT_SECONDS = 20.0
# a low estimate, so that a request is rather counted too large than too small
CHARS_PER_TOKEN = 3
# a provider limit holds for all requests of an account, so every client shares one pacer
SHARED_PACER = RequestPacer()
PROVIDER_SECONDS_KEY = "_provider_seconds"
REPAIR_INSTRUCTION = (
    "Your previous reply did not validate against the required JSON schema. "
    "Validation error: {error}\nReply again with only a JSON object that satisfies the schema."
)

SchemaT = TypeVar("SchemaT", bound=BaseModel)
CompletionFn = Callable[..., dict]


class LLMBadRequestError(RuntimeError):
    """The provider rejected the request, for example a malformed tool call from the model."""


class LLMCacheMissError(RuntimeError):
    """Offline mode is on and the request is not in the cache."""


class LLMRateLimitError(RuntimeError):
    """The provider has no room for the request soon, for example because the day's requests are
    used up. `retry_after_seconds` is the wait that it asks for."""

    def __init__(self, message: str, retry_after_seconds: float):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LLMUnavailableError(RuntimeError):
    """The provider cannot be reached, so the next request would fail too."""


# ============= Accounting =============


@dataclass
class UsageStats:
    """
    Per-client counters. `malformed_outputs` counts first attempts that failed validation.

    `provider_seconds` sums the response time of each call as measured when the provider
    answered it; a cache hit adds the stored time, so replays report the original latency.
    """

    calls: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    structured_calls: int = 0
    malformed_outputs: int = 0
    fallbacks: int = 0
    bad_requests: int = 0
    per_model_tokens: dict[str, dict[str, int]] = field(default_factory=dict)
    provider_seconds: float = 0.0

    def add_usage(self, model: str, usage: dict) -> None:
        """Accumulate token usage for one response."""
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        model_dict = self.per_model_tokens.setdefault(model, {"prompt": 0, "completion": 0})
        model_dict["prompt"] += prompt_tokens
        model_dict["completion"] += completion_tokens

    @property
    def total_tokens(self) -> int:
        """Prompt plus completion tokens."""
        return self.prompt_tokens + self.completion_tokens


@dataclass
class LLMResponse:
    """Normalized chat completion. `tool_calls` items are `{id, name, arguments}`, and
    `seconds` is the response time measured when the provider answered."""

    content: str | None
    tool_calls: list[dict]
    usage: dict
    model: str
    finish_reason: str | None
    cached: bool
    seconds: float


# ============= Client =============


class LLMClient:
    """Chat completions through a SHA-256 keyed disk cache."""

    def __init__(
        self,
        api_key: str | None,
        cache: DiskCache,
        o_offline: bool = False,
        completion_fn: CompletionFn | None = None,
        pacer: RequestPacer = SHARED_PACER,
    ):
        """
        Build the client.

        Parameters
        ----------
        api_key : str | None
            Groq API key; required only on a cache miss.
        cache : DiskCache
            Response cache.
        o_offline : bool
            Raise `LLMCacheMissError` instead of calling the provider on a miss.
        completion_fn : CompletionFn | None
            Replacement for the provider call, taking the request kwargs and returning the
            response as a dict. Used by tests.
        pacer : RequestPacer
            Delays requests within the limit per minute.
        """
        self.cache = cache
        self.o_offline = o_offline
        self.stats = UsageStats()
        self._api_key = api_key
        self._completion_fn = completion_fn
        self._pacer = pacer
        self._groq_client: groq.Groq | None = None

    # ============= Provider call =============

    def _provider_completion(self, model: str, **request_kwargs: Any) -> dict:
        """
        Call Groq within its limits.

        Parameters
        ----------
        model : str
            Groq model id.
        **request_kwargs : Any
            The rest of the request.

        Returns
        -------
        raw_dict : dict
            The response with the seconds that the provider needed for it, without any wait.

        Raises
        ------
        LLMRateLimitError
            The provider asks for a wait that no limit per minute explains.
        LLMUnavailableError
            The last attempt did not reach the provider.
        """
        if self._completion_fn is not None:
            return self._completion_fn(model=model, **request_kwargs)

        if self._groq_client is None:
            if not self._api_key:
                raise LLMCacheMissError("cache miss and no GROQ_API_KEY configured")
            # every retry is decided below, where the wait that the provider asks for is known
            self._groq_client = groq.Groq(api_key=self._api_key, max_retries=0)

        prompt_chars = sum(len(message["content"] or "") for message in request_kwargs["messages"])
        tokens = prompt_chars / CHARS_PER_TOKEN + request_kwargs["max_completion_tokens"]
        for attempt_index in range(MAX_TRANSIENT_RETRIES):
            self._pacer.wait(model, tokens)
            started = time.monotonic()
            try:
                response = self._groq_client.chat.completions.with_raw_response.create(
                    model=model, **request_kwargs
                )
            except groq.RateLimitError as error:
                self._pacer.read(model, error.response.headers)
                wait_seconds = float(
                    error.response.headers.get("retry-after") or UNNAMED_LIMIT_WAIT_SECONDS
                )
                if wait_seconds > MAX_LIMIT_WAIT_SECONDS:
                    raise LLMRateLimitError(str(error), wait_seconds) from error
                reason = str(error)
            except (groq.APIConnectionError, groq.InternalServerError) as error:
                wait_seconds = RETRY_BACKOFF_SECONDS * (attempt_index + 1)
                reason = str(error)
                o_last_attempt = attempt_index + 1 == MAX_TRANSIENT_RETRIES
                if o_last_attempt and isinstance(error, groq.APIConnectionError):
                    raise LLMUnavailableError(f"cannot reach the provider: {error}") from error
            else:
                self._pacer.read(model, response.headers)
                raw_dict = response.parse().model_dump()
                raw_dict[PROVIDER_SECONDS_KEY] = round(time.monotonic() - started, 3)
                return raw_dict
            logger.warning("no answer, next attempt in %.0f s: %s", wait_seconds, reason)
            time.sleep(wait_seconds)

        raise RuntimeError(f"Groq request failed after {MAX_TRANSIENT_RETRIES} attempts")

    # ============= Public API =============

    def chat(
        self,
        model: str,
        messages: list[dict],
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        response_format: dict | None = None,
        tools: list[dict] | None = None,
        seed: int | None = 0,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        """
        Run one chat completion, served from the cache when possible.

        Parameters
        ----------
        model : str
            Groq model id.
        messages : list[dict]
            OpenAI-format messages.
        temperature : float
            Sampling temperature.
        max_tokens : int
            Completion token limit, which includes what the model reasons before it answers.
        response_format : dict | None
            For example `{"type": "json_object"}`.
        tools : list[dict] | None
            OpenAI-format tool schemas.
        seed : int | None
            Provider sampling seed.
        reasoning_effort : str | None
            How much the model reasons, for example `low`; the model's own default when None.

        Returns
        -------
        response : LLMResponse
            Normalized response.

        Raises
        ------
        LLMBadRequestError
            The provider rejected the request; this outcome is cached too, so reruns
            reproduce it. A request that is too large for the plan is not cached, because
            another plan may take it.
        """
        params: dict[str, Any] = {"temperature": temperature, "max_completion_tokens": max_tokens}
        if response_format is not None:
            params["response_format"] = response_format
        if tools:
            params["tools"] = tools
        if seed is not None:
            params["seed"] = seed
        if reasoning_effort is not None:
            params["reasoning_effort"] = reasoning_effort

        key = cache_key(model, messages, params)
        self.stats.calls += 1
        cached_dict = self.cache.get(key)

        if cached_dict is not None:
            self.stats.cache_hits += 1
            return self._to_response(model, cached_dict, o_cached=True)

        if self.o_offline:
            raise LLMCacheMissError(f"offline mode and no cached response for key {key}")

        started = time.monotonic()
        try:
            raw_dict = self._provider_completion(model=model, messages=messages, **params)
        except groq.BadRequestError as error:
            raw_dict = {"error": {"type": "bad_request", "message": str(error)}}
        except groq.APIStatusError as error:
            if error.status_code != HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
                raise
            self.stats.bad_requests += 1
            # the provider's own text names the account, and this one is stored with the incident
            raise LLMBadRequestError("request too large for the plan") from error
        raw_dict.setdefault(PROVIDER_SECONDS_KEY, round(time.monotonic() - started, 3))

        self.cache.put(key, raw_dict)
        return self._to_response(model, raw_dict, o_cached=False)

    def _to_response(self, model: str, raw_dict: dict, o_cached: bool) -> LLMResponse:
        """Convert a stored provider response into an `LLMResponse`, raising cached errors."""
        seconds = float(raw_dict.get(PROVIDER_SECONDS_KEY) or 0.0)
        self.stats.provider_seconds += seconds
        if "error" in raw_dict:
            self.stats.bad_requests += 1
            raise LLMBadRequestError(raw_dict["error"].get("message", "bad request"))

        usage = raw_dict.get("usage") or {}
        self.stats.add_usage(model, usage)
        choice = (raw_dict.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        tool_calls_list = [
            {
                "id": tool_call.get("id"),
                "name": (tool_call.get("function") or {}).get("name"),
                "arguments": (tool_call.get("function") or {}).get("arguments") or "{}",
            }
            for tool_call in message.get("tool_calls") or []
        ]
        return LLMResponse(
            content=message.get("content"),
            tool_calls=tool_calls_list,
            usage=usage,
            model=model,
            finish_reason=choice.get("finish_reason"),
            cached=o_cached,
            seconds=seconds,
        )

    def structured(
        self,
        model: str,
        messages: list[dict],
        schema: type[SchemaT],
        max_tokens: int = DEFAULT_MAX_TOKENS,
        validator: Callable[[SchemaT], None] | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[SchemaT | None, dict]:
        """
        Request a JSON object, validate it with Pydantic, and retry once with the error.

        Parameters
        ----------
        model : str
            Groq model id.
        messages : list[dict]
            OpenAI-format messages; the schema is appended to the last system message.
        schema : type[BaseModel]
            Pydantic model the reply must satisfy.
        max_tokens : int
            Completion token limit.
        validator : Callable | None
            Extra semantic check run after Pydantic validation; raises `ValueError` on failure.
        reasoning_effort : str | None
            As in `chat`.

        Returns
        -------
        parsed : BaseModel | None
            Validated object, or None when both attempts failed and the caller must fall back.
        attempt_info : dict
            `{"attempts", "malformed_first", "errors", "tokens", "last_parsed", "calls"}`, where
            `last_parsed` is the latest reply that passed the schema but possibly failed the
            semantic validator, so callers can salvage its valid parts, and `calls` has one
            `{messages, reply, usage, seconds, cached, error}` per attempt.
        """
        self.stats.structured_calls += 1
        schema_text = json.dumps(schema.model_json_schema(), sort_keys=True)
        request_messages = [
            *messages[:-1],
            {
                "role": messages[-1]["role"],
                "content": f"{messages[-1]['content']}\n\nReply with a JSON object matching "
                f"this JSON schema:\n{schema_text}",
            },
        ]
        attempt_info: dict[str, Any] = {
            "attempts": 0,
            "malformed_first": False,
            "errors": [],
            "tokens": 0,
            "last_parsed": None,
            "calls": [],
        }

        for attempt_index in range(2):
            attempt_info["attempts"] += 1
            call_dict: dict[str, Any] = {"messages": request_messages}
            attempt_info["calls"].append(call_dict)
            try:
                response = self.chat(
                    model,
                    request_messages,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    reasoning_effort=reasoning_effort,
                )
            except LLMBadRequestError as error:
                error_text = f"provider rejected output: {error}"
            else:
                call_dict.update(
                    reply=response.content,
                    usage=response.usage,
                    seconds=response.seconds,
                    cached=response.cached,
                )
                attempt_info["tokens"] += int(response.usage.get("total_tokens") or 0)
                try:
                    parsed = schema.model_validate_json(response.content or "")
                    attempt_info["last_parsed"] = parsed
                    if validator is not None:
                        validator(parsed)
                    return parsed, attempt_info
                except (ValidationError, ValueError) as error:
                    error_text = str(error)[:2000]
                request_messages = [
                    *request_messages,
                    {"role": "assistant", "content": response.content or ""},
                ]

            call_dict["error"] = error_text
            attempt_info["errors"].append(error_text)
            if attempt_index == 0:
                attempt_info["malformed_first"] = True
                self.stats.malformed_outputs += 1
                request_messages = [
                    *request_messages,
                    {"role": "user", "content": REPAIR_INSTRUCTION.format(error=error_text)},
                ]

        self.stats.fallbacks += 1
        return None, attempt_info
