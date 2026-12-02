"""GitHub adapter: listing merged pulls (COLLECTOR 3)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from assay.sources import GitHubSource
from assay.transport import HttpClient, RateLimiters, Response

FIXTURES = Path(__file__).parent / "fixtures" / "github"
REPO = "acme/payments-core"
FIRST_PAGE = (
    "https://api.github.com/repos/acme/payments-core/pulls"
    "?state=closed&sort=updated&direction=desc&per_page=2"
)
PAGES = [FIRST_PAGE, f"{FIRST_PAGE}&page=2", f"{FIRST_PAGE}&page=3"]
TOKEN = "tok-9f3Qx7LmZ2"
NOW = 1_800_000_000.0


def at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


class FakeBackend:
    """Answers each URL from ``pages``. ``calls`` lists the URLs requested and ``sent``
    the headers of each, in order."""

    def __init__(self, pages: dict[str, Response]) -> None:
        self.pages = pages
        self.calls: list[str] = []
        self.sent: list[dict[str, str]] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        self.calls.append(url)
        self.sent.append(dict(headers))
        assert url in self.pages, f"no page scripted for {url}"
        return self.pages[url]


class FakeClock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_source() -> tuple[GitHubSource, FakeBackend]:
    """A source over the three fixture pages; pages 1 and 2 link to the next one."""
    pages: dict[str, Response] = {}
    for number, url in enumerate(PAGES, start=1):
        body = (FIXTURES / f"pulls_closed_page{number}.json").read_bytes()
        link = {} if number == len(PAGES) else {"Link": f'<{PAGES[number]}>; rel="next"'}
        pages[url] = Response(200, link, body)
    backend = FakeBackend(pages)
    clock = FakeClock()
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=TOKEN,
        token_name="GITHUB_TOKEN",
        clock=clock.time,
        sleep=clock.sleep,
        rng=lambda: 0.5,
    )
    return GitHubSource(REPO, client, page_size=2), backend


def test_with_since_the_listing_stops_before_the_last_page() -> None:
    # Page 2 ends with a pull last updated 2026-11-18T09:30:05Z, before ``since``: nothing on
    # page 3 can have been merged at or after it.
    source, backend = make_source()
    pulls = list(source.list_merged_pulls(at("2026-11-19T00:00:00Z")))
    assert backend.calls == PAGES[:2]
    assert [pull.number for pull in pulls] == [31]


def test_without_since_every_page_is_read_and_pulls_come_oldest_first() -> None:
    source, backend = make_source()
    pulls = list(source.list_merged_pulls(None))
    assert backend.calls == PAGES
    assert [pull.number for pull in pulls] == [26, 27, 28, 29, 31]  # 30 is closed, not merged
    assert all(
        pull.is_merged and pull.merged_at is not None and pull.merged_at.tzinfo is not None
        for pull in pulls
    )


def test_since_is_inclusive_and_breaks_ties_by_number() -> None:
    since = at("2026-11-18T09:30:00Z")
    source, _ = make_source()
    pulls = list(source.list_merged_pulls(since))
    assert [pull.number for pull in pulls] == [28, 29, 31]
    assert [pull.merged_at for pull in pulls[:2]] == [since, since]


def test_since_excludes_what_merged_one_second_earlier() -> None:
    source, _ = make_source()
    pulls = list(source.list_merged_pulls(at("2026-11-18T09:30:01Z")))
    assert [pull.number for pull in pulls] == [31]


def test_the_first_page_is_requested_with_the_github_accept_header() -> None:
    source, backend = make_source()
    list(source.list_merged_pulls(None))
    assert backend.calls[:1] == [FIRST_PAGE]
    assert [headers.get("Accept") for headers in backend.sent[:1]] == [
        "application/vnd.github+json"
    ]
