"""Keeps the model requests of this process within the provider's tokens per minute."""

import threading
import time
from collections.abc import Callable, Mapping

# ============= Constants =============

LIMIT_HEADER = "x-ratelimit-limit-tokens"
LEFT_HEADER = "x-ratelimit-remaining-tokens"
SECONDS_PER_MINUTE = 60.0
ROUNDING_TOLERANCE = 1e-6


class RequestPacer:
    """
    Delays a request until the minute has room for it, so that it is not sent only to be refused.

    Every response names the tokens per minute that the provider allows and those that are left.
    What is left is taken to grow back evenly up to the limit. Nothing is delayed before the first
    response, because nothing is known.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """
        Start without knowledge of any limit.

        Parameters
        ----------
        clock : Callable[[], float]
            Monotonic clock, injectable for tests.
        sleep : Callable[[float], None]
            Waits for a number of seconds.
        """
        self.clock = clock
        self.sleep = sleep
        self._left_dict: dict[str, tuple[float, float, float]] = {}
        self._lock = threading.Lock()

    def _take(self, model: str, tokens: float) -> float:
        """One-line helper taking the tokens, or returning the seconds until they are there."""
        with self._lock:
            if model not in self._left_dict:
                return 0.0
            limit, left, updated_at = self._left_dict[model]
            now = self.clock()
            left = min(limit, left + (now - updated_at) * limit / SECONDS_PER_MINUTE)
            needed = min(tokens, limit)
            if needed - left > ROUNDING_TOLERANCE:
                return (needed - left) * SECONDS_PER_MINUTE / limit
            self._left_dict[model] = (limit, left - needed, now)
            return 0.0

    def wait(self, model: str, tokens: float) -> None:
        """
        Return when the model's minute has room for a request.

        Parameters
        ----------
        model : str
            Model id. Each model has limits of its own.
        tokens : float
            Tokens that the request can use at most. More than the limit counts as the limit.
        """
        while (seconds := self._take(model, tokens)) > 0:
            self.sleep(seconds)

    def read(self, model: str, headers: Mapping[str, str]) -> None:
        """One-line helper noting the limit and what is left, when a response names both."""
        limit, left = headers.get(LIMIT_HEADER), headers.get(LEFT_HEADER)
        if limit and left and float(limit) > 0:
            with self._lock:
                self._left_dict[model] = (float(limit), float(left), self.clock())
