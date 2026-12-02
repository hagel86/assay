"""An HTTP client with retries, a shared rate-limit budget and errors that carry no secret.

The network sits behind :class:`Backend`, and the clock, the sleep and the random source are
injected, so every behaviour here is testable without a socket or a real delay.
"""

from __future__ import annotations

import logging
import math
import random
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, timedelta
from email.utils import parsedate_to_datetime
from typing import NoReturn, Protocol
from urllib.parse import urljoin, urlsplit

from assay.config.redact import scrub
from assay.config.schema import RateLimitConfig, RetryConfig

BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 60.0
SECONDARY_RATE_LIMIT_WAIT = 60.0
RESET_SOURCE = "the rate-limit reset"
RETRY_AFTER_SOURCE = "Retry-After"
SECONDARY_SOURCE = "the secondary rate limit wait"

_LOG = logging.getLogger(__name__)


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

    def __init__(
        self,
        method: str,
        host: str,
        path: str,
        attempts: int,
        last_status: int | None = None,
        last_error: str | None = None,
    ) -> None:
        self.method, self.host, self.path, self.attempts = method, host, path, attempts
        self.last_status, self.last_error = last_status, last_error
        last = f"HTTP {last_status}" if last_status is not None else last_error
        suffix = f"; last: {last}" if last else ""
        super().__init__(f"{method} {host}{path} failed after {attempts} attempt(s){suffix}")


class RateLimitAbandoned(TransportError):
    """A rate-limit wait is longer than ``rate_limit.max_wait``. ``source`` names where the
    wait came from. The collector checkpoints and exits 3 for it."""

    def __init__(
        self,
        host: str,
        wait: timedelta,
        max_wait: timedelta,
        source: str = RESET_SOURCE,
    ) -> None:
        self.host, self.wait, self.max_wait, self.source = host, wait, max_wait, source
        super().__init__(
            f"rate limit on {host}: {source} is {wait.total_seconds():.0f}s away, "
            f"more than the {max_wait.total_seconds():.0f}s allowed"
        )


class _Budget:
    """What the host last reported about the quota; ``None`` means unknown."""

    def __init__(self) -> None:
        self.remaining: int | None = None
        self.reset_at: float | None = None


class RateLimiters:
    """The budgets of one run. Clients that share an instance share a budget per
    (host, token name)."""

    def __init__(self) -> None:
        self._budgets: dict[tuple[str, str | None], _Budget] = {}

    def budget(self, host: str, token_name: str | None) -> _Budget:
        return self._budgets.setdefault((host, token_name), _Budget())


def _host(url: str) -> str:
    return urlsplit(url).netloc.rpartition("@")[2]


def _integer(value: str | None) -> int | None:
    try:
        return None if value is None else int(value)
    except ValueError:
        return None


def _seconds(whole: int) -> float:
    """``whole`` as a float; an integer too big for one is an unbounded wait, so infinity."""
    try:
        return float(whole)
    except OverflowError:
        return math.inf


def _retry_after(response: Response, now: float) -> float | None:
    """``Retry-After`` as seconds from ``now``: an integer, or an HTTP-date (a past date is
    0). None when absent or neither."""
    value = response.header("Retry-After")
    seconds = _integer(value)
    if seconds is not None:
        if seconds < 0:
            return None
        return _seconds(seconds)
    if value is None:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - now)


def _limit_wait(response: Response, now: float) -> tuple[float | None, str]:
    """How long a 403 or 429 asks us to wait, and where that came from. In GitHub's order:
    ``Retry-After``; an empty primary quota (403 only), until its reset; a secondary limit
    named in the body, at least a minute. None for a plain refusal."""
    retry_after = _retry_after(response, now)
    if retry_after is not None:
        return retry_after, RETRY_AFTER_SOURCE
    remaining = _integer(response.header("X-RateLimit-Remaining"))
    reset_at = _integer(response.header("X-RateLimit-Reset"))
    if response.status == 403 and remaining == 0 and reset_at is not None:
        return max(0.0, _seconds(reset_at) - now), RESET_SOURCE
    if _is_secondary(response):
        return SECONDARY_RATE_LIMIT_WAIT, SECONDARY_SOURCE
    return None, RETRY_AFTER_SOURCE


def _span(seconds: float) -> timedelta:
    try:
        return timedelta(seconds=seconds)
    except OverflowError:
        return timedelta.max


def _is_secondary(response: Response) -> bool:
    return "secondary rate limit" in response.body.decode("utf-8", "replace").lower()


_LINK = re.compile(r"<([^>]*)>([^,<]*)")
_REL = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]*)"|([^\s;,]+))')


def _is_next(params: str) -> bool:
    found = _REL.search(params)
    return found is not None and "next" in (found.group(1) or found.group(2)).lower().split()


def _origin(url: str) -> tuple[str, str, int] | None:
    """The (scheme, host, port) a URL talks to, or None if the URL has userinfo or
    no host. Any ``@`` in the authority counts as userinfo, so ``evil\\@host``, which
    some parsers read as host ``evil``, is refused too."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if "@" in parts.netloc or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or (443 if parts.scheme == "https" else 80)


def _next_link(response: Response) -> str | None:
    for target, params in _LINK.findall(response.header("Link") or ""):
        if _is_next(params):
            return str(target)
    return None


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
        self._limiters = limiters
        self._token = token
        self._token_name = token_name
        self._retry = retry or RetryConfig()
        self._rate_limit = rate_limit or RateLimitConfig()
        self._clock = clock
        self._sleep = sleep
        self._rng = rng

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> Response:
        parts = urlsplit(url)
        secrets = (self._token,) if self._token is not None else ()
        host, path = _host(url), scrub(parts.path or "/", secrets)
        budget = self._limiters.budget(host, self._token_name)
        sent = dict(headers or {})
        if self._token is not None:
            sent["Authorization"] = f"Bearer {self._token}"
        attempts = self._retry.max_attempts
        last_status: int | None = None
        last_error: str | None = None
        for attempt in range(attempts):
            self._wait_for_quota(budget, host)
            wait: float | None = None
            source = RETRY_AFTER_SOURCE
            try:
                response = self._backend.request(method, url, sent, body)
            except BackendError as error:
                last_status, last_error = None, type(error).__name__
            else:
                last_status, last_error = response.status, None
                self._record_quota(budget, response)
                if response.status < 400:
                    return response
                if response.status == 401:
                    self._abort(AuthError(method, host, path, response.status))
                if response.status in (403, 429):
                    wait, source = _limit_wait(response, self._clock())
                if wait is None and response.status != 429 and response.status < 500:
                    self._abort(HttpStatusError(method, host, path, response.status))
            if attempt < attempts - 1:
                if wait is not None:
                    self._wait_at_most(wait, host, source)
                else:
                    backoff = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2**attempt)
                    self._sleep(self._rng() * backoff)
        self._abort(RetriesExhausted(method, host, path, attempts, last_status, last_error))

    def paginate(self, url: str, *, headers: Mapping[str, str] | None = None) -> Iterator[Response]:
        """Yield each page, requesting the next one only when the consumer asks for it."""
        origin = _origin(url)
        next_url: str | None = url
        while next_url is not None:
            response = self.request("GET", next_url, headers=headers)
            yield response
            target = _next_link(response)
            next_url = None if target is None else urljoin(next_url, target)
            if next_url is not None and (origin is None or _origin(next_url) != origin):
                raise TransportError(
                    f"a next link leaves {_host(url)} or changes scheme or port; not following it"
                )

    def _abort(self, error: TransportError) -> NoReturn:
        """Log a transport failure without secrets, then raise it."""
        _LOG.warning("%s", error)
        raise error

    def _wait_at_most(self, wait: float, host: str, source: str = RESET_SOURCE) -> None:
        """Sleep ``wait`` seconds, unless that outlasts ``rate_limit.max_wait``."""
        max_wait = self._rate_limit.max_wait
        if wait > max_wait.total_seconds():
            self._abort(RateLimitAbandoned(host, _span(wait), max_wait, source))
        self._sleep(wait)

    def _wait_for_quota(self, budget: _Budget, host: str) -> None:
        if budget.remaining is None or budget.reset_at is None:
            return
        if budget.remaining >= self._rate_limit.reserve:
            return
        wait = budget.reset_at - self._clock()
        if wait > 0:
            self._wait_at_most(wait, host)

    @staticmethod
    def _record_quota(budget: _Budget, response: Response) -> None:
        remaining = _integer(response.header("X-RateLimit-Remaining"))
        reset_at = _integer(response.header("X-RateLimit-Reset"))
        if remaining is None or reset_at is None:
            budget.remaining = budget.reset_at = None
        else:
            budget.remaining, budget.reset_at = remaining, _seconds(reset_at)
