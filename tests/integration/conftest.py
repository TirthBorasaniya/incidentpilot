"""Integration fixtures: these tests need the running sandbox and are excluded by default."""

import os

import httpx
import pytest
from dotenv import load_dotenv

from incidentpilot.common.config import load_config

load_dotenv()


@pytest.fixture(scope="session")
def live_config() -> dict:
    """Live endpoints; skips the session when the sandbox is not reachable."""
    live_dict = load_config("eval/live.yaml")
    try:
        httpx.get(f"{live_dict['injector_url']}/health", timeout=3).raise_for_status()
    except httpx.HTTPError:
        pytest.skip("sandbox fault injector is not reachable; run make sandbox-up")
    if not os.environ.get("INJECTOR_TOKEN"):
        pytest.skip("INJECTOR_TOKEN is not set")
    return live_dict
