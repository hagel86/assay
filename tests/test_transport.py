"""HTTP transport: retries, rate-limit waits, shared budgets and secret-free errors."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import timedelta

import pytest

from assay.config.schema import RateLimitConfig, RetryConfig
from assay.transport import (
    AuthError,
    BackendError,
    HttpClient,
    HttpStatusError,
    RateLimitAbandoned,
    RateLimiters,
    Response,
    RetriesExhausted,
    TransportError,
)

TOKEN = "tok-9f3Qx7LmZ2"
HOST = "api.example.test"
URL = f"https://{HOST}/repos/o/r/pulls"
NOW = 1_800_000_000.0


class ScriptedBackend:
    """Answers with the scripted outcomes in order and logs every call."""

    def __init__(self, *script: Response | BackendError) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        self.calls.append((method, url, dict(headers)))
        outcome = self._script.pop(0)
        if isinstance(outcome, BackendError):
            raise outcome
        return outcome


class FakeClock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def sequence(*values: float) -> Callable[[], float]:
    """A random source that returns the given values in order, then the last one forever."""
    remaining = list(values)
    return lambda: remaining.pop(0) if len(remaining) > 1 else remaining[0]


def ok(**headers: str) -> Response:
    return Response(200, {k.replace("_", "-"): v for k, v in headers.items()}, b"{}")


def status(code: int, **headers: str) -> Response:
    return Response(code, {k.replace("_", "-"): v for k, v in headers.items()}, b"")


def quota(remaining: int, reset: float) -> dict[str, str]:
    return {"X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": str(int(reset))}


def make_client(
    backend: ScriptedBackend,
    clock: FakeClock,
    *,
    limiters: RateLimiters | None = None,
    token: str | None = TOKEN,
    token_name: str | None = "GITHUB_TOKEN",
    max_attempts: int = 6,
    reserve: int = 100,
    max_wait: timedelta = timedelta(minutes=30),
    rng: Callable[[], float] = lambda: 0.5,
) -> HttpClient:
    return HttpClient(
        backend,
        limiters=limiters if limiters is not None else RateLimiters(),
        token=token,
        token_name=token_name,
        retry=RetryConfig(max_attempts=max_attempts),
        rate_limit=RateLimitConfig(reserve=reserve, max_wait=max_wait),
        clock=clock.time,
        sleep=clock.sleep,
        rng=rng,
    )


# --- retries ---


@pytest.mark.parametrize(
    "failure",
    [BackendError("connection reset"), status(429), status(500), status(503)],
    ids=["network-error", "429", "500", "503"],
)
def test_a_transient_failure_is_retried_with_jittered_backoff(
    failure: Response | BackendError,
) -> None:
    clock = FakeClock()
    backend = ScriptedBackend(failure, failure, ok())
    client = make_client(backend, clock, rng=sequence(0.25, 0.5, 0.75))

    response = client.request("GET", URL)

    assert response.status == 200
    assert len(backend.calls) == 3
    assert clock.sleeps == [0.25 * 1.0, 0.5 * 2.0]


def test_backoff_never_exceeds_the_cap() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(*[status(503)] * 9)
    client = make_client(backend, clock, max_attempts=9, rng=sequence(0.999))

    with pytest.raises(RetriesExhausted):
        client.request("GET", URL)

    assert len(backend.calls) == 9
    assert len(clock.sleeps) == 8
    assert all(0 <= seconds <= 60 for seconds in clock.sleeps)
    assert clock.sleeps[5:] == [0.999 * 32, 0.999 * 60, 0.999 * 60]


def test_a_rng_of_zero_gives_zero_sleeps() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(*[status(500)] * 4)
    client = make_client(backend, clock, max_attempts=4, rng=sequence(0.0))

    with pytest.raises(RetriesExhausted):
        client.request("GET", URL)

    assert clock.sleeps == [0.0, 0.0, 0.0]


def test_max_attempts_counts_every_attempt_including_the_first() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(*[status(500)] * 10)
    client = HttpClient(
        backend, limiters=RateLimiters(), clock=clock.time, sleep=clock.sleep, rng=lambda: 0.5
    )

    with pytest.raises(RetriesExhausted) as info:
        client.request("GET", URL)

    assert len(backend.calls) == 6
    assert len(clock.sleeps) == 5
    assert info.value.attempts == 6


def test_one_attempt_means_no_retry_and_no_sleep() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(503), status(503))
    client = make_client(backend, clock, max_attempts=1)

    with pytest.raises(RetriesExhausted):
        client.request("GET", URL)

    assert len(backend.calls) == 1
    assert clock.sleeps == []


# --- statuses that are not retried ---


@pytest.mark.parametrize("code", [200, 204, 304])
def test_a_status_below_400_is_returned_as_it_is(code: int) -> None:
    backend = ScriptedBackend(status(code), ok())

    assert make_client(backend, FakeClock()).request("GET", URL).status == code
    assert len(backend.calls) == 1


def test_a_401_raises_auth_error_after_one_call() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(401), ok())
    client = make_client(backend, clock)

    with pytest.raises(AuthError) as info:
        client.request("GET", URL)

    assert isinstance(info.value, HttpStatusError)
    assert isinstance(info.value, TransportError)
    assert info.value.status == 401
    assert len(backend.calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("code", [403, 404, 422])
def test_other_client_errors_raise_without_a_retry(code: int) -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(code), ok())
    client = make_client(backend, clock)

    with pytest.raises(HttpStatusError) as info:
        client.request("GET", URL)

    assert not isinstance(info.value, AuthError)
    assert info.value.status == code
    assert len(backend.calls) == 1


# --- no secret in errors ---


def _failures(clock: FakeClock) -> Iterator[BaseException]:
    url = f"{URL}?access_token=q-secret-77"
    for outcomes, attempts in (([status(503)] * 2, 2), ([status(404)], 6), ([status(401)], 6)):
        client = make_client(ScriptedBackend(*outcomes), clock, max_attempts=attempts)
        with pytest.raises(TransportError) as info:
            client.request("GET", url)
        yield info.value


def test_errors_name_method_host_and_path_but_no_secret() -> None:
    for error in _failures(FakeClock()):
        for text in (str(error), repr(error), repr(error.args)):
            assert "GET" in text
            assert HOST in text
            assert "/repos/o/r/pulls" in text
            assert TOKEN not in text
            assert "q-secret-77" not in text
            assert "access_token" not in text


# --- request headers ---


def test_the_bearer_token_is_sent_and_caller_headers_pass_through() -> None:
    backend = ScriptedBackend(ok())
    client = make_client(backend, FakeClock())

    client.request("GET", URL, headers={"Accept": "application/vnd.github+json"})

    sent = backend.calls[0][2]
    assert sent["Authorization"] == f"Bearer {TOKEN}"
    assert sent["Accept"] == "application/vnd.github+json"


def test_no_authorization_header_without_a_token() -> None:
    backend = ScriptedBackend(ok())
    client = make_client(backend, FakeClock(), token=None, token_name=None)

    client.request("GET", URL)

    assert "Authorization" not in backend.calls[0][2]


# --- rate limit ---


def test_a_low_quota_makes_the_next_request_wait_for_the_reset() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(50, NOW + 120)), ok())
    client = make_client(backend, clock)

    client.request("GET", URL)
    assert clock.sleeps == []
    client.request("GET", URL)

    assert clock.sleeps == [120.0]
    assert len(backend.calls) == 2


def test_the_wait_starts_only_when_the_quota_is_below_the_reserve() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(100, NOW + 120)), ok())
    client = make_client(backend, clock, reserve=100)

    client.request("GET", URL)
    client.request("GET", URL)

    assert clock.sleeps == []


def test_a_reset_in_the_past_needs_no_wait() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(0, NOW - 5)), ok())
    client = make_client(backend, clock)

    client.request("GET", URL)
    client.request("GET", URL)

    assert clock.sleeps == []
    assert len(backend.calls) == 2


def test_quota_header_names_are_case_insensitive() -> None:
    clock = FakeClock()
    low = Response(
        200, {"x-ratelimit-remaining": "3", "x-ratelimit-reset": str(int(NOW + 60))}, b""
    )
    backend = ScriptedBackend(low, ok())
    client = make_client(backend, clock)

    client.request("GET", URL)
    client.request("GET", URL)

    assert clock.sleeps == [60.0]


def test_a_wait_beyond_max_wait_is_abandoned_without_sleeping() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(0, NOW + 31 * 60)), ok())
    client = make_client(backend, clock, max_wait=timedelta(minutes=30))

    client.request("GET", URL)
    with pytest.raises(RateLimitAbandoned) as info:
        client.request("GET", URL)

    assert isinstance(info.value, TransportError)
    assert info.value.host == HOST
    assert info.value.wait == timedelta(minutes=31)
    assert info.value.max_wait == timedelta(minutes=30)
    assert clock.sleeps == []
    assert len(backend.calls) == 1


def test_after_waiting_the_budget_is_unknown_again() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(5, NOW + 120)), ok(), ok())
    client = make_client(backend, clock)

    for _ in range(3):
        client.request("GET", URL)

    assert clock.sleeps == [120.0]


def test_clients_with_the_same_host_and_token_name_share_one_budget() -> None:
    clock = FakeClock()
    limiters = RateLimiters()
    first = make_client(ScriptedBackend(ok(**quota(1, NOW + 90))), clock, limiters=limiters)
    second_backend = ScriptedBackend(ok())
    second = make_client(second_backend, clock, limiters=limiters)

    first.request("GET", URL)
    second.request("GET", URL)

    assert clock.sleeps == [90.0]
    assert len(second_backend.calls) == 1


def test_a_different_token_name_has_its_own_budget() -> None:
    clock = FakeClock()
    limiters = RateLimiters()
    first = make_client(ScriptedBackend(ok(**quota(1, NOW + 90))), clock, limiters=limiters)
    other = make_client(ScriptedBackend(ok()), clock, limiters=limiters, token_name="OTHER_TOKEN")

    first.request("GET", URL)
    other.request("GET", URL)

    assert clock.sleeps == []


def test_separate_limiter_registries_share_nothing() -> None:
    clock = FakeClock()
    first = make_client(ScriptedBackend(ok(**quota(1, NOW + 90))), clock)
    second = make_client(ScriptedBackend(ok()), clock)

    first.request("GET", URL)
    second.request("GET", URL)

    assert clock.sleeps == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-RateLimit-Remaining": "5"},
        {"X-RateLimit-Reset": str(int(NOW + 60))},
        {"X-RateLimit-Remaining": "lots", "X-RateLimit-Reset": "soon"},
    ],
    ids=["none", "no-reset", "no-remaining", "not-integers"],
)
def test_missing_or_malformed_quota_headers_never_cause_a_wait(headers: dict[str, str]) -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**headers), ok())
    client = make_client(backend, clock)

    client.request("GET", URL)
    client.request("GET", URL)

    assert clock.sleeps == []
    assert len(backend.calls) == 2


def test_a_429_without_quota_headers_is_still_retried() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429), ok())
    client = make_client(backend, clock)

    assert client.request("GET", URL).status == 200
    assert len(backend.calls) == 2


# --- pagination ---


def link(*pairs: tuple[str, str]) -> dict[str, str]:
    return {"Link": ", ".join(f'<{url}>; rel="{rel}"' for url, rel in pairs)}


def page_url(number: int, host: str = HOST) -> str:
    return f"https://{host}/x?page={number}"


def test_paginate_follows_rel_next_lazily() -> None:
    backend = ScriptedBackend(
        Response(200, link((page_url(2), "next"), (page_url(3), "last")), b"1"),
        Response(200, link((page_url(1), "prev"), (page_url(3), "next")), b"2"),
        Response(200, link((page_url(2), "prev")), b"3"),
    )
    client = make_client(backend, FakeClock())

    pages = client.paginate(page_url(1))
    first = next(pages)

    assert first.body == b"1"
    assert [call[1] for call in backend.calls] == [page_url(1)]
    assert [page.body for page in pages] == [b"2", b"3"]
    assert [call[1] for call in backend.calls] == [page_url(1), page_url(2), page_url(3)]


def test_pagination_retries_a_failed_page() -> None:
    backend = ScriptedBackend(
        Response(200, link((page_url(2), "next")), b"1"),
        status(503),
        Response(200, {}, b"2"),
    )
    client = make_client(backend, FakeClock())

    assert [page.body for page in client.paginate(page_url(1))] == [b"1", b"2"]
    assert [call[1] for call in backend.calls] == [page_url(1), page_url(2), page_url(2)]


def test_a_next_link_on_another_host_is_refused_and_never_requested() -> None:
    backend = ScriptedBackend(
        Response(200, link((page_url(2, host="evil.example.test"), "next")), b"1"),
        ok(),
    )
    client = make_client(backend, FakeClock())
    pages = client.paginate(page_url(1))

    assert next(pages).body == b"1"
    with pytest.raises(TransportError):
        next(pages)

    assert [call[1] for call in backend.calls] == [page_url(1)]
