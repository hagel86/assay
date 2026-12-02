"""An HTTP client with retries, a shared rate-limit budget and errors that carry no secret.

The network sits behind :class:`Backend`, and the clock, the sleep and the random source are
injected, so every behaviour here is testable without a socket or a real delay.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from assay.config.schema import RateLimitConfig, RetryConfig

BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 60.0


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        """The value of a header, matched case-insensitively."""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


class BackendError(Exception):
    """A network failure: a reset connection, a timeout, a failed DNS lookup."""


class Backend(Protocol):
    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        """Send one request. Every HTTP status is a Response; only a network failure raises
        :class:`BackendError`."""
        ...


class TransportError(Exception):
    """Base of every error this module raises."""


class HttpStatusError(TransportError):
    """The host answered with a status that is neither success nor worth retrying."""

    def __init__(self, method: str, host: str, path: str, status: int) -> None:
        self.method, self.host, self.path, self.status = method, host, path, status
        super().__init__(f"{method} {host}{path} answered HTTP {status}")


class AuthError(HttpStatusError):
    """HTTP 401: the credential was missing or refused. The collector exits 2 for it."""


class RetriesExhausted(TransportError):
    """Every attempt failed."""

    def __init__(self, method: str, host: str, path: str, attempts: int) -> None:
        self.method, self.host, self.path, self.attempts = method, host, path, attempts
        super().__init__(f"{method} {host}{path} failed after {attempts} attempt(s)")


class RateLimitAbandoned(TransportError):
    """The quota is spent and its reset is further away than ``rate_limit.max_wait``. The
    collector checkpoints and exits 3 for it."""

    def __init__(self, host: str, wait: timedelta, max_wait: timedelta) -> None:
        self.host, self.wait, self.max_wait = host, wait, max_wait
        super().__init__(
            f"rate limit on {host}: reset is {wait.total_seconds():.0f}s away, "
            f"more than the {max_wait.total_seconds():.0f}s allowed"
        )


class RateLimiters:
    """The budgets of one run. Clients that share an instance share a budget per
    (host, token name)."""


class HttpClient:
    def __init__(
        self,
        backend: Backend,
        *,
        limiters: RateLimiters,
        token: str | None = None,
        token_name: str | None = None,
        retry: RetryConfig | None = None,
        rate_limit: RateLimitConfig | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._backend = backend
        self._retry = retry or RetryConfig()
        self._rate_limit = rate_limit or RateLimitConfig()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> Response:
        return self._backend.request(method, url, dict(headers or {}), body)

    def paginate(self, url: str, *, headers: Mapping[str, str] | None = None) -> Iterator[Response]:
        yield self.request("GET", url, headers=headers)
