"""HTTP transport: retries, rate-limit waits, shared budgets and secret-free errors."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import timedelta
from email.utils import formatdate
from urllib.parse import quote

import pytest

from assay.config.redact import scrub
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


@pytest.mark.parametrize("code", [200, 204, 304, 399])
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


@pytest.mark.parametrize("code", [400, 403, 404, 422])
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


def test_the_same_token_name_on_another_host_has_its_own_budget() -> None:
    clock = FakeClock()
    limiters = RateLimiters()
    first = make_client(ScriptedBackend(ok(**quota(1, NOW + 90))), clock, limiters=limiters)
    other = make_client(ScriptedBackend(ok()), clock, limiters=limiters)

    first.request("GET", URL)
    other.request("GET", "https://other.example.test/repos/o/r/pulls")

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


def test_a_429_that_reports_an_empty_quota_makes_the_retry_wait_for_the_reset() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429, **quota(0, NOW + 60)), ok())
    client = make_client(backend, clock, rng=sequence(0.5))

    assert client.request("GET", URL).status == 200

    # The jittered backoff first (0.5 * 1 s), then the rest of the 60 s until the reset.
    assert clock.sleeps == [0.5, 59.5]


def test_a_wait_exactly_as_long_as_max_wait_is_allowed() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(0, NOW + 30 * 60)), ok())
    client = make_client(backend, clock, max_wait=timedelta(minutes=30))

    client.request("GET", URL)
    client.request("GET", URL)

    assert clock.sleeps == [1800.0]


def test_credentials_in_a_url_are_dropped_from_error_messages() -> None:
    backend = ScriptedBackend(status(404))
    client = make_client(backend, FakeClock())

    with pytest.raises(HttpStatusError) as info:
        client.request("GET", f"https://octocat:pw-8841@{HOST}/repos/o/r/pulls")

    for text in (str(info.value), repr(info.value), repr(info.value.args), info.value.host):
        assert "octocat" not in text
        assert "pw-8841" not in text
    assert info.value.host == HOST


def test_retries_exhausted_reports_the_last_status() -> None:
    client = make_client(ScriptedBackend(status(502), status(503)), FakeClock(), max_attempts=2)

    with pytest.raises(RetriesExhausted) as info:
        client.request("GET", URL)

    assert info.value.last_status == 503
    assert info.value.last_error is None
    assert "503" in str(info.value)


def test_retries_exhausted_reports_a_network_failure_without_its_message() -> None:
    failure = BackendError(f"connect to {URL}?access_token=q-secret-77 timed out")
    client = make_client(ScriptedBackend(status(503), failure), FakeClock(), max_attempts=2)

    with pytest.raises(RetriesExhausted) as info:
        client.request("GET", URL)

    assert info.value.last_status is None
    assert info.value.last_error == "BackendError"
    assert "BackendError" in str(info.value)
    assert "q-secret-77" not in str(info.value) + repr(info.value)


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


@pytest.mark.parametrize(
    "target",
    [
        "http://api.example.test/x?page=2",
        "https://api.example.test:8443/x?page=2",
        "https://evil.example.test/x?page=2",
        "https://api.example.test.evil.test/x?page=2",
        "https://evil.test\\@api.example.test/x?page=2",
        "https://user:pw@api.example.test/x?page=2",
        "ftp://api.example.test/x?page=2",
        "http://api.example.test:443/x?page=2",
        "ftp://api.example.test:443/x?page=2",
    ],
    ids=[
        "plain-http",
        "other-port",
        "other-host",
        "suffix-host",
        "backslash-userinfo",
        "userinfo",
        "ftp",
        "http-on-443",
        "ftp-on-443",
    ],
)
def test_a_next_link_that_changes_scheme_host_port_or_carries_userinfo_is_refused(
    target: str,
) -> None:
    backend = ScriptedBackend(Response(200, link((target, "next")), b"1"), ok())
    pages = make_client(backend, FakeClock()).paginate(page_url(1))

    assert next(pages).body == b"1"
    with pytest.raises(TransportError):
        next(pages)

    assert [call[1] for call in backend.calls] == [page_url(1)]


@pytest.mark.parametrize(
    "target",
    ["https://API.EXAMPLE.TEST/x?page=2", "https://api.example.test:443/x?page=2", "/x?page=2"],
    ids=["host-case", "explicit-default-port", "relative"],
)
def test_a_next_link_on_the_same_origin_is_followed(target: str) -> None:
    backend = ScriptedBackend(Response(200, link((target, "next")), b"1"), Response(200, {}, b"2"))
    client = make_client(backend, FakeClock())

    assert [page.body for page in client.paginate(page_url(1))] == [b"1", b"2"]


@pytest.mark.parametrize(
    ("header", "followed"),
    [
        ('<https://api.example.test/x?page=2>; rel="next-archive"', False),
        ('<https://api.example.test/x?page=2>; rel="prev next"', True),
        ("<https://api.example.test/x?page=2>; rel=next", True),
        ('<https://api.example.test/x?page=2>; title="next"; rel="last"', False),
    ],
    ids=["next-archive", "token-list", "unquoted", "next-only-in-title"],
)
def test_the_link_parser_matches_rel_tokens_exactly(header: str, followed: bool) -> None:
    backend = ScriptedBackend(Response(200, {"Link": header}, b"1"), Response(200, {}, b"2"))
    client = make_client(backend, FakeClock())

    pages = [page.body for page in client.paginate(page_url(1))]

    assert pages == ([b"1", b"2"] if followed else [b"1"])


def test_no_next_link_is_followed_from_a_url_that_carries_userinfo() -> None:
    backend = ScriptedBackend(
        Response(200, link((f"https://user:pw@{HOST}/x?page=2", "next")), b"1"),
        ok(),
    )
    client = make_client(backend, FakeClock())
    pages = client.paginate(f"https://user:pw@{HOST}/x?page=1")

    assert next(pages).body == b"1"
    with pytest.raises(TransportError):
        next(pages)

    assert len(backend.calls) == 1


# --- Retry-After, secondary rate limits, secret scrubbing (C4.6) ---

SECONDARY_RATE_LIMIT_BODY = (
    b'{"message":"You have exceeded a secondary rate limit. Please wait a few minutes'
    b' before you try again.","documentation_url":'
    b'"https://docs.github.com/rest/overview/rate-limits-for-the-rest-api#about-secondary-rate-limits"}'
)

PERMISSION_403_BODY = b'{"message":"Resource not accessible by integration"}'


def test_a_403_with_retry_after_waits_that_long_and_succeeds() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, Retry_After="7"), ok())
    client = make_client(backend, clock)

    response = client.request("GET", URL)

    assert response.status == 200
    assert clock.sleeps == [7.0]
    assert len(backend.calls) == 2


def test_a_403_with_a_secondary_rate_limit_message_waits_at_least_60s_then_retries() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(Response(403, {}, SECONDARY_RATE_LIMIT_BODY), ok())
    client = make_client(backend, clock)

    response = client.request("GET", URL)

    assert response.status == 200
    assert len(backend.calls) == 2
    assert clock.sleeps != []
    assert clock.sleeps[0] >= 60


def test_a_plain_permission_403_is_not_retried() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(Response(403, {}, PERMISSION_403_BODY), ok())
    client = make_client(backend, clock)

    with pytest.raises(HttpStatusError) as info:
        client.request("GET", URL)

    assert not isinstance(info.value, AuthError)
    assert info.value.status == 403
    assert len(backend.calls) == 1
    assert clock.sleeps == []


def test_on_a_429_retry_after_beats_the_jittered_backoff() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429, Retry_After="7"), ok())
    client = make_client(backend, clock, rng=sequence(0.25))

    response = client.request("GET", URL)

    assert response.status == 200
    assert clock.sleeps == [7.0]
    assert len(backend.calls) == 2


def test_a_retry_after_over_the_cap_under_no_wait_raises_rate_limit_abandoned() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429, Retry_After="7"), ok())
    client = make_client(backend, clock, max_wait=timedelta(0))

    with pytest.raises(RateLimitAbandoned) as info:
        client.request("GET", URL)

    assert info.value.host == HOST
    assert info.value.wait == timedelta(seconds=7)
    assert info.value.max_wait == timedelta(0)
    assert clock.sleeps == []
    assert len(backend.calls) == 1


def test_scrub_replaces_each_known_secret_value_with_stars() -> None:
    assert scrub(f"/repos/o/r/contents/{TOKEN}", [TOKEN]) == "/repos/o/r/contents/***"
    assert scrub("/repos/o/r/pulls", [TOKEN]) == "/repos/o/r/pulls"


def test_a_transport_error_scrubs_the_credential_in_the_path_and_drops_userinfo(
    caplog: pytest.LogCaptureFixture,
) -> None:
    path_url = f"https://{HOST}/repos/o/r/contents/{TOKEN}"
    userinfo_url = f"https://octocat:{TOKEN}@{HOST}/repos/o/r/pulls"
    clock = FakeClock()

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HttpStatusError) as path_info:
            make_client(ScriptedBackend(status(404)), clock).request("GET", path_url)
        with pytest.raises(HttpStatusError) as userinfo_info:
            make_client(ScriptedBackend(status(404)), clock).request("GET", userinfo_url)

    for error in (path_info.value, userinfo_info.value):
        for text in (str(error), repr(error), repr(error.args)):
            assert TOKEN not in text
            assert "octocat" not in text
            assert f"{TOKEN}@" not in text
    assert path_info.value.path == "/repos/o/r/contents/***"
    assert "***" in str(path_info.value)
    assert userinfo_info.value.host == HOST
    assert userinfo_info.value.path == "/repos/o/r/pulls"
    assert caplog.records
    assert TOKEN not in caplog.text
    assert "octocat" not in caplog.text


def test_a_retry_after_abandon_names_retry_after_as_the_source() -> None:
    backend = ScriptedBackend(status(429, Retry_After="7"), ok())
    client = make_client(backend, FakeClock(), max_wait=timedelta(0))

    with pytest.raises(RateLimitAbandoned) as info:
        client.request("GET", URL)

    assert "Retry-After" in str(info.value)
    assert "reset" not in str(info.value)


def test_a_quota_abandon_names_the_rate_limit_reset_as_the_source() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(**quota(0, NOW + 31 * 60)), ok())
    client = make_client(backend, clock, max_wait=timedelta(minutes=30))

    client.request("GET", URL)
    with pytest.raises(RateLimitAbandoned) as info:
        client.request("GET", URL)

    assert "reset" in str(info.value)
    assert "Retry-After" not in str(info.value)


def test_retry_after_may_be_an_http_date_counted_from_the_injected_clock() -> None:
    clock = FakeClock()
    date = formatdate(NOW + 30, usegmt=True)
    backend = ScriptedBackend(status(429, Retry_After=date), ok())

    assert make_client(backend, clock).request("GET", URL).status == 200

    assert clock.sleeps == [30.0]


def test_an_http_date_in_the_past_is_a_wait_of_zero_not_a_negative_one() -> None:
    clock = FakeClock()
    date = formatdate(NOW - 100, usegmt=True)
    backend = ScriptedBackend(status(403, Retry_After=date), ok())

    assert make_client(backend, clock).request("GET", URL).status == 200

    assert clock.sleeps == [0.0]


def test_a_retry_after_that_is_neither_seconds_nor_a_date_is_ignored() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429, Retry_After="soon"), ok())

    assert make_client(backend, clock, rng=sequence(0.5)).request("GET", URL).status == 200

    assert clock.sleeps == [0.5]


# --- Gauntlet round 2 (C4.6) ---


@pytest.mark.parametrize("code", [403, 429])
@pytest.mark.parametrize(
    "value",
    ["9" * 400, "10000000000000000", "Fri, 31 Dec 9999 23:59:59 GMT"],
    ids=["beyond-float", "beyond-timedelta", "year-9999"],
)
def test_a_huge_retry_after_is_abandoned_not_an_overflow(code: int, value: str) -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(code, Retry_After=value), ok())

    with pytest.raises(RateLimitAbandoned) as info:
        make_client(backend, clock).request("GET", URL)

    assert info.value.source == "Retry-After"
    assert clock.sleeps == []
    assert len(backend.calls) == 1


def test_a_negative_retry_after_is_not_a_wait_so_a_403_is_not_retried() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, Retry_After="-1"), ok())

    with pytest.raises(HttpStatusError):
        make_client(backend, clock).request("GET", URL)

    assert len(backend.calls) == 1
    assert clock.sleeps == []


def test_a_negative_retry_after_on_a_429_falls_back_to_the_jittered_backoff() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(429, Retry_After="-1"), ok())

    make_client(backend, clock, rng=sequence(0.5)).request("GET", URL)

    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("code", [403, 429])
def test_a_retry_after_of_zero_retries_at_once(code: int) -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(code, Retry_After="0"), ok())

    assert make_client(backend, clock, rng=sequence(0.5)).request("GET", URL).status == 200

    assert clock.sleeps == [0.0]


def test_the_retry_after_header_name_is_case_insensitive() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(Response(429, {"retry-after": "7"}, b""), ok())

    make_client(backend, clock).request("GET", URL)

    assert clock.sleeps == [7.0]


def test_an_http_date_without_a_zone_is_utc_whatever_the_local_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "America/Edmonton")
    time.tzset()
    try:
        clock = FakeClock()
        asctime = time.asctime(time.gmtime(NOW + 30))  # "Fri Jan 15 08:00:30 2027", no zone
        backend = ScriptedBackend(status(429, Retry_After=asctime), ok())

        make_client(backend, clock).request("GET", URL)

        assert clock.sleeps == [30.0]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_scrub_replaces_every_occurrence_and_ignores_an_empty_secret() -> None:
    assert scrub(f"/{TOKEN}/x/{TOKEN}", [TOKEN, ""]) == "/***/x/***"
    assert scrub("/plain/path", [""]) == "/plain/path"


def test_scrub_replaces_the_longest_of_overlapping_secrets_first() -> None:
    assert scrub("/abcdef", ["abc", "abcdef"]) == "/***"
    assert scrub("/abcdef", ["abcdef", "abc"]) == "/***"


def test_scrub_keeps_the_case_of_everything_else() -> None:
    assert scrub(f"/Org/Repo/{TOKEN}", [TOKEN]) == "/Org/Repo/***"


@pytest.mark.parametrize("encoded", ["tok%2Fen%2BQ%207", "tok%2fen%2bQ%207", "tok/en%2BQ%207"])
def test_scrub_also_replaces_the_percent_encoded_secret(encoded: str) -> None:
    assert scrub(f"/repos/{encoded}/x", ["tok/en+Q 7"]) == "/repos/***/x"


def test_a_percent_encoded_credential_in_the_path_is_scrubbed_from_the_error() -> None:
    secret = "tok/en+Q 7"
    url = f"https://{HOST}/repos/o/r/contents/{quote(secret, safe='')}"
    client = make_client(ScriptedBackend(status(404)), FakeClock(), token=secret)

    with pytest.raises(HttpStatusError) as info:
        client.request("GET", url)

    assert info.value.path == "/repos/o/r/contents/***"
    assert quote(secret, safe="") not in str(info.value)


def test_a_403_with_an_empty_quota_waits_for_the_reset_then_retries() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, **quota(0, NOW + 120)), ok())

    assert make_client(backend, clock).request("GET", URL).status == 200

    assert clock.sleeps == [120.0]
    assert len(backend.calls) == 2


def test_a_403_with_an_empty_quota_and_a_reset_beyond_max_wait_is_abandoned() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, **quota(0, NOW + 31 * 60)), ok())
    client = make_client(backend, clock, max_wait=timedelta(minutes=30))

    with pytest.raises(RateLimitAbandoned) as info:
        client.request("GET", URL)

    assert "reset" in str(info.value)
    assert clock.sleeps == []
    assert len(backend.calls) == 1


def test_a_403_with_quota_left_is_a_permission_error_and_not_retried() -> None:
    backend = ScriptedBackend(status(403, **quota(5, NOW + 120)), ok())

    with pytest.raises(HttpStatusError):
        make_client(backend, FakeClock(), reserve=0).request("GET", URL)

    assert len(backend.calls) == 1


def test_a_403_with_an_empty_quota_and_a_reset_in_the_past_retries_at_once() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, **quota(0, NOW - 10)), ok())

    make_client(backend, clock).request("GET", URL)

    assert clock.sleeps == [0.0]


def test_retry_after_beats_an_empty_quota_on_a_403() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, Retry_After="7", **quota(0, NOW + 120)), ok())

    make_client(backend, clock).request("GET", URL)

    assert clock.sleeps == [7.0, 113.0]  # Retry-After first; the empty quota then holds to reset


def test_a_secondary_limit_429_without_retry_after_waits_60s_not_the_short_backoff() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(Response(429, {}, SECONDARY_RATE_LIMIT_BODY), ok())

    make_client(backend, clock, rng=sequence(0.5)).request("GET", URL)

    assert clock.sleeps == [60.0]


# --- Gauntlet round 3 (C4.6): a huge X-RateLimit-Reset ---

HUGE = "9" * 400


def raised(action: Callable[[], object]) -> BaseException | None:
    """What ``action`` raised, so a crash shows as a failed assertion and not a traceback."""
    try:
        action()
    except Exception as error:
        return error
    return None


def test_a_403_with_an_empty_quota_and_a_huge_reset_is_abandoned_not_an_overflow() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(status(403, X_RateLimit_Remaining="0", X_RateLimit_Reset=HUGE), ok())

    outcome = raised(lambda: make_client(backend, clock).request("GET", URL))

    assert isinstance(outcome, RateLimitAbandoned), repr(outcome)
    assert clock.sleeps == []
    assert len(backend.calls) == 1
    assert "reset" in str(outcome)


def test_a_huge_reset_on_a_success_is_no_crash_and_the_next_request_is_abandoned() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(ok(X_RateLimit_Remaining="0", X_RateLimit_Reset=HUGE), ok())
    client = make_client(backend, clock)

    first = raised(lambda: client.request("GET", URL))
    second = raised(lambda: client.request("GET", URL))

    assert first is None, repr(first)
    assert isinstance(second, RateLimitAbandoned), repr(second)
    assert clock.sleeps == []
    assert len(backend.calls) == 1


# --- Gauntlet round 3 (C4.6): pins that pass on the current code and kill surviving mutants ---


def test_an_empty_quota_403_waits_for_the_reset_even_with_a_secondary_limit_body() -> None:
    clock = FakeClock()
    backend = ScriptedBackend(
        Response(
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW + 120))},
            SECONDARY_RATE_LIMIT_BODY,
        ),
        ok(),
    )

    make_client(backend, clock).request("GET", URL)

    assert clock.sleeps == [120.0]


def retry_after_429(seconds: int) -> Response:
    return status(429, Retry_After=str(seconds))


def retry_after_403(seconds: int) -> Response:
    return status(403, Retry_After=str(seconds))


def reset_403(seconds: int) -> Response:
    return status(403, **quota(0, NOW + seconds))


def quota_hold(seconds: int) -> Response:
    return ok(**quota(0, NOW + seconds))


@pytest.mark.parametrize(
    "first",
    [retry_after_429, retry_after_403, reset_403, quota_hold],
    ids=["retry-after-429", "retry-after-403", "reset-403", "quota-hold"],
)
def test_a_wait_of_exactly_max_wait_is_slept_and_one_second_more_is_abandoned(
    first: Callable[[int], Response],
) -> None:
    limit = 30 * 60
    clock = FakeClock()
    allowed = make_client(
        ScriptedBackend(first(limit), ok(), ok()), clock, max_wait=timedelta(seconds=limit)
    )
    allowed.request("GET", URL)
    allowed.request("GET", URL)
    assert clock.sleeps == [float(limit)]

    clock = FakeClock()
    backend = ScriptedBackend(first(limit + 1), ok(), ok())
    refused = make_client(backend, clock, max_wait=timedelta(seconds=limit))
    with pytest.raises(RateLimitAbandoned):
        refused.request("GET", URL)
        refused.request("GET", URL)
    assert clock.sleeps == []


def test_the_secondary_limit_wait_is_checked_against_max_wait_exactly() -> None:
    body = SECONDARY_RATE_LIMIT_BODY
    clock = FakeClock()
    make_client(
        ScriptedBackend(Response(403, {}, body), ok()), clock, max_wait=timedelta(seconds=60)
    ).request("GET", URL)
    assert clock.sleeps == [60.0]

    clock = FakeClock()
    client = make_client(
        ScriptedBackend(Response(403, {}, body), ok()), clock, max_wait=timedelta(seconds=59)
    )
    with pytest.raises(RateLimitAbandoned):
        client.request("GET", URL)
    assert clock.sleeps == []
