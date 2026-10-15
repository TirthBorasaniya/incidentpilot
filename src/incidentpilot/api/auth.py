"""Always-on webhook defenses: shared-secret authentication, a request size limit, and a
per-source rate limit, applied by an ASGI middleware before the body is parsed."""

import hmac
import json
import logging
import time
from collections import deque
from collections.abc import Callable

from incidentpilot.common.settings import Settings

logger = logging.getLogger(__name__)

# ============= Constants =============

GUARDED_PATH_PREFIX = "/webhook/"
TOKEN_HEADER = b"x-incidentpilot-token"
AUTHORIZATION_HEADER = b"authorization"
BEARER_PREFIX = "bearer "
RATE_WINDOW_SECONDS = 60.0
MAX_TRACKED_SOURCES = 10_000


# ============= Rate limiting =============


class SlidingWindowLimiter:
    """Allows at most `limit` events per source in any `window_seconds` interval."""

    def __init__(
        self,
        limit: int,
        window_seconds: float = RATE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        """
        Configure the limiter.

        Parameters
        ----------
        limit : int
            Maximum events per source per window.
        window_seconds : float
            Window length.
        clock : Callable[[], float]
            Monotonic clock, injectable for tests.
        """
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self._events_dict: dict[str, deque[float]] = {}

    def allow(self, source: str) -> bool:
        """
        Record an event for a source and report whether it is within the limit.

        Parameters
        ----------
        source : str
            Client address.

        Returns
        -------
        is_allowed : bool
            False when the source already used its budget in the current window; a refused
            event is not recorded, so a blocked source recovers once its window passes.
        """
        now = self.clock()
        events = self._events_dict.setdefault(source, deque())
        while events and now - events[0] >= self.window_seconds:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(now)
        if len(self._events_dict) > MAX_TRACKED_SOURCES:
            self._prune(now)
        return True

    def _prune(self, now: float) -> None:
        """Drop sources with no events inside the window, bounding memory."""
        stale_list = [
            source
            for source, events in self._events_dict.items()
            if not events or now - events[-1] >= self.window_seconds
        ]
        for source in stale_list:
            del self._events_dict[source]


# ============= Authentication =============


def extract_token(headers_list: list[tuple[bytes, bytes]]) -> str:
    """
    Read the shared secret from `X-IncidentPilot-Token` or an `Authorization: Bearer` header.

    Parameters
    ----------
    headers_list : list[tuple[bytes, bytes]]
        Raw ASGI headers.

    Returns
    -------
    token : str
        The presented token, empty when absent. Alertmanager v0.27 cannot set custom
        headers, so it presents the secret as a bearer token.
    """
    header_dict = {name.lower(): value for name, value in headers_list}
    if TOKEN_HEADER in header_dict:
        return header_dict[TOKEN_HEADER].decode("latin-1")
    authorization = header_dict.get(AUTHORIZATION_HEADER, b"").decode("latin-1")
    if authorization.lower().startswith(BEARER_PREFIX):
        return authorization[len(BEARER_PREFIX) :].strip()
    return ""


def token_matches(presented: str, expected: str) -> bool:
    """Compare tokens in constant time; an unconfigured secret never matches."""
    return bool(expected) and hmac.compare_digest(presented.encode(), expected.encode())


# ============= Middleware =============


class WebhookGuardMiddleware:
    """
    ASGI middleware for `/webhook/*`, in this order: rate limit by source, declared body
    size, token, then a counted read of the body so a missing or false Content-Length
    cannot smuggle an oversize payload.
    """

    def __init__(self, app, settings: Settings, limiter: SlidingWindowLimiter | None = None):
        """
        Wrap an ASGI app.

        Parameters
        ----------
        app : ASGIApp
            Application to protect.
        settings : Settings
            Supplies the webhook token, size limit and rate limit.
        limiter : SlidingWindowLimiter | None
            Rate limiter; built from settings when None.
        """
        self.app = app
        self.max_bytes = settings.max_request_bytes
        token = settings.webhook_token.get_secret_value() if settings.webhook_token else ""
        self.expected_token = token
        self.limiter = limiter or SlidingWindowLimiter(settings.rate_limit_per_minute)

    async def __call__(self, scope, receive, send):
        """Apply the defenses to HTTP requests under the guarded prefix."""
        if scope["type"] != "http" or not scope["path"].startswith(GUARDED_PATH_PREFIX):
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        source = client[0] if client else "unknown"
        if not self.limiter.allow(source):
            logger.warning("webhook rate limit exceeded", extra={"source": source})
            await self._reject(send, 429, "rate limit exceeded", [(b"retry-after", b"60")])
            return

        headers_list = scope["headers"]
        declared = next((v for k, v in headers_list if k.lower() == b"content-length"), b"0")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await self._reject(send, 413, "request body too large")
            return

        if not token_matches(extract_token(headers_list), self.expected_token):
            logger.warning("webhook authentication failed", extra={"source": source})
            await self._reject(send, 401, "invalid or missing webhook token")
            return

        received_bytes = 0
        too_large = False

        async def counting_receive():
            nonlocal received_bytes, too_large
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_bytes:
                    too_large = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        response_started = False

        async def guarded_send(message):
            nonlocal response_started
            if too_large and not response_started:
                response_started = True
                await self._reject(send, 413, "request body too large")
                return
            if not too_large:
                response_started = response_started or message["type"] == "http.response.start"
                await send(message)

        await self.app(scope, counting_receive, guarded_send)

    @staticmethod
    async def _reject(send, status_code: int, detail: str, extra_headers=None) -> None:
        """Send a JSON error response."""
        body = json.dumps({"detail": detail}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *(extra_headers or []),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
