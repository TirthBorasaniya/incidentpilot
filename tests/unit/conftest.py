"""Shared fixtures for unit tests: an isolated database and a scripted LLM transport."""

import json

import pytest

from incidentpilot.common.audit import init_db
from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient


class ScriptedCompletions:
    """Completion function returning queued replies and recording every request."""

    def __init__(self, replies_list: list):
        self.replies_list = list(replies_list)
        self.requests_list: list[dict] = []

    def __call__(self, **request_kwargs) -> dict:
        self.requests_list.append(request_kwargs)
        reply = self.replies_list.pop(0)
        if callable(reply):
            reply = reply(request_kwargs)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict) and "choices" in reply:
            return reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """A fresh SQLite database wired into settings."""
    path = tmp_path / "incidents.db"
    monkeypatch.setenv("DB_PATH", str(path))
    init_db(path)
    return path


@pytest.fixture
def make_llm(tmp_path):
    """Factory building an LLMClient whose provider is a scripted reply queue."""

    def factory(replies_list: list) -> tuple[LLMClient, ScriptedCompletions]:
        scripted = ScriptedCompletions(replies_list)
        client = LLMClient(None, DiskCache(tmp_path / "llm-cache"), completion_fn=scripted)
        return client, scripted

    return factory
