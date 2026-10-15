"""Tests for the always-on webhook defenses: shared-secret auth, size limit, rate limit."""

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from incidentpilot.api.auth import (
    SlidingWindowLimiter,
    WebhookGuardMiddleware,
    extract_token,
    token_matches,
)
from incidentpilot.common.settings import Settings

pytestmark = pytest.mark.unit


def make_client(token="secret", max_bytes=1024, limit=60, clock=None):
    settings = Settings(
        webhook_token=SecretStr(token) if token else None,
        max_request_bytes=max_bytes,
        rate_limit_per_minute=limit,
    )
    app = FastAPI()
    app.add_middleware(
        WebhookGuardMiddleware,
        settings=settings,
        limiter=SlidingWindowLimiter(limit, clock=clock) if clock else None,
    )

    @app.post("/webhook/alert")
    async def webhook(request: Request):
        return {"bytes": len(await request.body())}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return TestClient(app)


def test_missing_and_wrong_tokens_are_rejected():
    client = make_client()

    assert client.post("/webhook/alert", content=b"{}").status_code == 401
    assert (
        client.post(
            "/webhook/alert", content=b"{}", headers={"X-IncidentPilot-Token": "nope"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/webhook/alert", content=b"{}", headers={"Authorization": "Basic secret"}
        ).status_code
        == 401
    )


def test_both_token_forms_are_accepted():
    client = make_client()

    assert (
        client.post(
            "/webhook/alert", content=b"{}", headers={"X-IncidentPilot-Token": "secret"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/webhook/alert", content=b"{}", headers={"Authorization": "Bearer secret"}
        ).status_code
        == 200
    )


def test_unconfigured_secret_fails_closed():
    client = make_client(token=None)

    assert (
        client.post(
            "/webhook/alert", content=b"{}", headers={"X-IncidentPilot-Token": ""}
        ).status_code
        == 401
    )
    assert not token_matches("", "")


def test_other_routes_are_not_guarded():
    assert make_client().get("/health").status_code == 200


def test_declared_oversize_body_is_rejected_before_auth():
    client = make_client(max_bytes=100)

    response = client.post(
        "/webhook/alert", content=b"x" * 101, headers={"X-IncidentPilot-Token": "secret"}
    )

    assert response.status_code == 413
    # an oversize body without a token is refused on size, so it is never read
    assert client.post("/webhook/alert", content=b"x" * 101).status_code == 413


def test_body_at_the_limit_passes():
    client = make_client(max_bytes=100)

    response = client.post(
        "/webhook/alert", content=b"x" * 100, headers={"X-IncidentPilot-Token": "secret"}
    )

    assert response.status_code == 200 and response.json() == {"bytes": 100}


def test_chunked_oversize_body_without_content_length_is_rejected():
    client = make_client(max_bytes=100)

    def chunks():
        yield b"x" * 60
        yield b"x" * 60

    response = client.post(
        "/webhook/alert", content=chunks(), headers={"X-IncidentPilot-Token": "secret"}
    )

    assert response.status_code == 413


def test_rate_limit_per_source_and_recovery():
    now = [0.0]
    client = make_client(limit=3, clock=lambda: now[0])
    headers = {"X-IncidentPilot-Token": "secret"}

    assert [
        client.post("/webhook/alert", content=b"{}", headers=headers).status_code for _ in range(4)
    ] == [200, 200, 200, 429]
    now[0] = 61.0
    assert client.post("/webhook/alert", content=b"{}", headers=headers).status_code == 200


def test_rate_limit_applies_before_authentication():
    """Token guessing is rate limited too."""
    now = [0.0]
    client = make_client(limit=2, clock=lambda: now[0])

    codes = [client.post("/webhook/alert", content=b"{}").status_code for _ in range(3)]

    assert codes == [401, 401, 429]


def test_limiter_is_per_source_and_bounded():
    limiter = SlidingWindowLimiter(1, window_seconds=10, clock=lambda: 0.0)

    assert limiter.allow("a") and not limiter.allow("a") and limiter.allow("b")


def test_extract_token_prefers_the_custom_header():
    headers = [(b"authorization", b"Bearer one"), (b"X-IncidentPilot-Token", b"two")]

    assert extract_token(headers) == "two"
    assert extract_token([(b"authorization", b"bearer  three ")]) == "three"
    assert extract_token([]) == ""
