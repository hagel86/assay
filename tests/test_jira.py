"""The ``jira`` tracker: the ticket mapping, the development panel, Basic
authentication, the typed errors, the built-in key pattern, and the run and pipeline
wiring that builds the tracker and probes it once.

Every scripted response lives under ``tests/fixtures/jira/``, written by hand in the
shapes the Jira Cloud REST v3 documents describe (a fake site's data only); the adapter
runs against the real ``HttpClient`` over a scripted backend, never a socket.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import GitRepo
from test_collect_cli import source_entry, write_config
from test_collect_pipeline import History, decision_of, good, make_effective, record_of, run_once
from test_transport import ScriptedBackend

import assay.collect.registry as registry
from assay.catalog.records import TrackerInfo
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect.record import build_statement
from assay.config.loader import load_config
from assay.config.schema import IssueTrackerConfig, RateLimitConfig, RetryConfig
from assay.sources.base import Commit, SourceProvider
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner
from assay.testing.fake_tracker import FakeTracker
from assay.trackers.base import Candidate, DevLink
from assay.trackers.jira import JiraCloud, JiraDataError
from assay.trackers.linking import (
    DEV_PANEL_SOURCE,
    JIRA_KEY_PATTERN,
    REGEX_SOURCE,
    LinkAmbiguous,
    dev_panel_link,
)
from assay.transport import HttpClient, RateLimiters, Response
from assay.transport.http import AuthError, Backend, HttpStatusError

HOST = "example.atlassian.net"
ROOT = f"https://{HOST}/rest/api/3"
USER = "collector-bot@example.invalid"  # made up: no real account holds it
TOKEN = "jira-tok-7f3Kq9WmZx"  # made up: no real credential has this shape
REPO = "acme/payments-core"
MYSELF_URL = f"{ROOT}/myself"
ISSUE_URL = f"{ROOT}/issue/PAY-12"
PANEL_URL = (
    f"https://{HOST}/rest/dev-status/1.0/issue/detail"
    "?issueId=10010&applicationType=GitHub&dataType=pullrequest"
)
COMMENTS_URL = f"{ROOT}/issue/PAY-12/comment"
COMMENTS_PAGE_0 = f"{COMMENTS_URL}?orderBy=created&startAt=0&maxResults=100"
COMMENTS_PAGE_2 = f"{COMMENTS_URL}?orderBy=created&startAt=3&maxResults=100"
TICKET_CREATED = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)  # the +0530 stamp's instant
FIRST_COMMIT = datetime(2026, 11, 2, 10, 30, tzinfo=UTC)
TICKET_BODY = "Charges time out, then refunds lag behind.\n\n- retry the refund"

FIXTURES = Path(__file__).parent / "fixtures" / "jira"


def served(name: str) -> Any:
    """A scripted body, written by hand in the documented shape of its endpoint."""
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def page(body: Any, status: int = 200) -> Response:
    return Response(status, {}, json.dumps(body).encode("utf-8"))


def raw(status: int, body: bytes) -> Response:
    return Response(status, {}, body)


def refused(status: int, headers: dict[str, str] | None = None) -> Response:
    return Response(status, headers or {}, b"")


def basic_header() -> str:
    """The Authorization header the two values build."""
    joined = f"{USER}:{TOKEN}".encode()
    return "Basic " + base64.b64encode(joined).decode("ascii")


def tracker(backend: Backend, **overrides: Any) -> JiraCloud:
    """The adapter over a backend that answers from a script; the client holds no token
    — Basic rides the adapter's own header."""
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=overrides.pop("clock", time.time),
        sleep=overrides.pop("sleep", lambda seconds: None),
        rng=lambda: 0.5,
    )
    overrides.setdefault("username", USER)
    overrides.setdefault("token", TOKEN)
    overrides.setdefault("source_host", "github.com")
    return JiraCloud(REPO, client, host=HOST, **overrides)


def candidate(first_commit_at: datetime | None = None, **kw: Any) -> Candidate:
    values: dict[str, Any] = {
        "repo": REPO,
        "pull_number": 5,
        "title": "Fix refund lag",
        "body": "See PAY-12",
        "commit_messages": ("fix refund lag",),
    }
    values.update(kw)
    return Candidate(first_commit_at=first_commit_at, **values)


def resolved_of(backend: ScriptedBackend, **overrides: Any) -> Any:
    return tracker(backend, **overrides).resolve(candidate())


def issue_flow(*panel: Response) -> list[Response]:
    """The responses one resolve reads: the issue, the panel, the two comment pages."""
    return [
        page(served("issue")),
        *panel,
        page(served("comments_page1")),
        page(served("comments_page2")),
    ]


# --- the pure development-panel match --------------------------------------------


def the_pull_link(url: str) -> DevLink:
    return DevLink(kind="pull", sha=None, pull_number=5, url=url)


def test_the_panel_holding_the_pull_is_matched_without_case() -> None:
    assert dev_panel_link(
        [the_pull_link("https://github.com/acme/payments-core/pull/5")], repo=REPO, number=5
    )
    assert dev_panel_link(
        [the_pull_link("https://github.com/ACME/Payments-Core/pull/5")], repo=REPO, number=5
    )


def test_a_panel_link_of_another_repository_or_number_is_not_the_candidate_s() -> None:
    links = [the_pull_link("https://github.com/acme/payments-core/pull/5")]
    assert not dev_panel_link(links, repo=REPO, number=6)
    assert not dev_panel_link(
        [DevLink("pull", None, 99, "https://github.com/acme/other/pull/99")],
        repo=REPO,
        number=99,
    )
    assert not dev_panel_link(
        [DevLink("commit", "abc123", None, f"https://github.com/{REPO}/commit/abc123")],
        repo=REPO,
        number=5,
    )
    assert not dev_panel_link([], repo=REPO, number=5)


def test_the_match_scans_past_the_entries_that_are_not_the_candidate_s() -> None:
    matching = the_pull_link("https://github.com/acme/payments-core/pull/5")
    before_the_number = DevLink("pull", None, None, "not a window at all")
    before_the_path = the_pull_link("https://github.com/acme/payments-core/pull/5/commits")

    assert dev_panel_link([before_the_number, before_the_path, matching], repo=REPO, number=5)
    assert dev_panel_link([before_the_path, before_the_number, matching], repo=REPO, number=5)


def test_a_url_that_is_not_this_repository_s_pull_matches_nothing() -> None:
    weird = [
        the_pull_link("https://github.com/acme/payments-core/pull/5/commits"),
        the_pull_link("https://github.com/other/placements/pull/5"),
        the_pull_link("not a url at all"),
        the_pull_link("https://github.com/acme/payments-core/issues/5"),
    ]
    assert not dev_panel_link(weird, repo=REPO, number=5)


# --- the probe -------------------------------------------------------------------


def test_the_probe_reads_myself_once_with_the_basic_header() -> None:
    backend = ScriptedBackend(page(served("myself")))

    tracker(backend).probe()

    assert [(method, url) for method, url, _ in backend.calls] == [("GET", MYSELF_URL)]
    headers = backend.calls[0][2]
    assert headers["Accept"] == "application/json"
    assert headers["Authorization"] == basic_header()
    assert TOKEN not in backend.calls[0][1]


def test_an_anonymous_tracker_sends_no_authorization_header() -> None:
    backend = ScriptedBackend(page(served("myself")))

    tracker(backend, username=None, token=None).probe()

    headers = backend.calls[0][2]
    assert "Authorization" not in headers, headers


def test_a_username_without_a_token_authenticates_nothing() -> None:
    # Only the pair builds the Basic header: half a credential is no credential, and
    # must not be sent as one.
    backend = ScriptedBackend(page(served("myself")))

    tracker(backend, token=None).probe()

    assert "Authorization" not in backend.calls[0][2], backend.calls[0][2]


def test_a_401_on_the_probe_names_neither_value() -> None:
    backend = ScriptedBackend(raw(401, b'{"message": "refused"}'))

    with pytest.raises(AuthError) as raised:
        tracker(backend).probe()

    for text in (str(raised.value), repr(raised.value)):
        assert USER not in text
        assert TOKEN not in text
        assert basic_header() not in text  # the assembled credential rides no message
    assert "401" in str(raised.value)


@pytest.mark.parametrize("status", [403, 404])
def test_a_refused_probe_raises(status: int) -> None:
    backend = ScriptedBackend(raw(status, b"{}"))

    with pytest.raises(HttpStatusError) as raised:
        tracker(backend).probe()

    assert str(status) in str(raised.value)


# --- the ticket mapping ----------------------------------------------------------


def test_resolve_maps_the_issue_endpoint_to_the_ticket() -> None:
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))

    resolved = resolved_of(backend)

    assert resolved is not None, "a pull whose key names a live ticket must resolve"
    assert [call[1] for call in backend.calls] == [
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]
    assert [call[0] for call in backend.calls] == ["GET"] * 4
    assert [call[2].get("Authorization") for call in backend.calls] == [basic_header()] * 4
    assert resolved.ticket.key == "PAY-12"
    assert resolved.ticket.title == "Refund lag after a timed-out charge"
    assert resolved.ticket.body == TICKET_BODY
    assert resolved.ticket.state == "In Progress"
    assert resolved.ticket.project == "PAY"
    assert resolved.ticket.created_at == TICKET_CREATED  # the +0530 stamp's instant
    assert resolved.ticket.dev_links == (
        DevLink("pull", None, 5, "https://github.com/acme/payments-core/pull/5"),
    )
    assert resolved.link_sources == (DEV_PANEL_SOURCE,)
    assert resolved.hints == ()  # no first-commit time, no hints


def test_the_panel_having_another_repository_s_pull_leaves_the_regex_source() -> None:
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel_other"))))

    resolved = resolved_of(backend)

    assert resolved is not None
    assert resolved.link_sources == (REGEX_SOURCE,)
    assert resolved.ticket.dev_links == (
        DevLink("pull", None, 99, "https://github.com/acme/other-repo/pull/99"),
    )


def test_resolve_links_by_the_tracker_s_own_project_keys_and_patterns() -> None:
    # The gate's filter holds at resolve as at the gate: a foreign key beside the
    # project's is not counted, so the pull is not ambiguous, and the ticket read is the
    # project's own key, by the configured patterns.
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))
    reader = tracker(backend, project_keys=("PAY",), link_patterns=(r"\b([A-Z]+-\d+)\b",))

    resolved = reader.resolve(candidate(body="PAY-12 and DOC-2"))

    assert resolved is not None
    assert resolved.ticket.key == "PAY-12"
    assert backend.calls[0][1] == ISSUE_URL


@pytest.mark.parametrize(
    ("answer", "at"),
    [(raw(403, b'{"message": "no development tools"}'), "403"), (raw(404, b"{}"), "404")],
)
def test_a_panel_that_cannot_be_read_leaves_the_regex_source(answer: Response, at: str) -> None:
    backend = ScriptedBackend(*issue_flow(answer))

    resolved = resolved_of(backend)

    assert resolved is not None
    assert resolved.link_sources == (REGEX_SOURCE,)
    assert resolved.ticket.dev_links == ()
    assert [call[1] for call in backend.calls] == [
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]


@pytest.mark.parametrize(
    ("body", "at"),
    [
        (b"<html>not json</html>", "not JSON"),
        (b'["a list", "not an object"]', "a list"),
        (b'{"translates": {}}', "no detail"),
        (b'{"detail": "a string"}', "a string detail"),
        (b'{"detail": [{"pullRequests": 7}]}', "pullRequests not a list"),
    ],
)
def test_a_panel_of_another_shape_is_no_tracker_side_link(body: bytes, at: str) -> None:
    backend = ScriptedBackend(
        page(served("issue")),
        Response(200, {}, body),
        page(served("comments_page1")),
        page(served("comments_page2")),
    )

    resolved = resolved_of(backend)

    assert resolved is not None
    assert resolved.link_sources == (REGEX_SOURCE,)
    assert resolved.ticket.dev_links == ()


def test_a_401_on_the_panel_raises() -> None:
    backend = ScriptedBackend(page(served("issue")), raw(401, b'{"message": "refused"}'))

    with pytest.raises(AuthError) as raised:
        resolved_of(backend)

    assert "rest/dev-status/1.0/issue/detail answered HTTP 401" in str(raised.value)
    for text in (str(raised.value), repr(raised.value)):
        assert basic_header() not in text  # the assembled credential rides no message


# --- inaccessible issues ---------------------------------------------------------


@pytest.mark.parametrize("status", [403, 404])
def test_a_refused_issue_is_no_ticket(status: int) -> None:
    # One ticket's restriction (403) or one gone (404) is not the source's error: the
    # pull skips as no_linked_ticket instead of stalling its source forever. This is
    # where jira differs from github_issues, whose 403 aborts the source.
    backend = ScriptedBackend(raw(status, b'{"message": "restricted"}'))

    reader = tracker(backend)

    assert reader.resolve(candidate()) is None
    assert [call[1] for call in backend.calls] == [ISSUE_URL]


def test_no_key_at_all_never_reaches_the_host() -> None:
    backend = ScriptedBackend()

    reader = tracker(backend)

    assert (
        reader.resolve(Candidate(repo=REPO, pull_number=5, title="nothing linked", body="")) is None
    )
    assert backend.calls == []


# --- comments --------------------------------------------------------------------


def test_comments_come_from_both_pages_and_the_cut_and_the_ghost_hold() -> None:
    # Comment 10001 is written before the first commit and is a hint; its author is
    # gone, so it reads as the ghost. Comment 10002 stands at the first commit itself
    # and comment 10003 was edited after it — neither is a hint.
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == ["10001", "10004"]
    assert [comment.author for comment in resolved.hints] == ["ghost", "Reporter Ana"]
    assert [comment.body for comment in resolved.hints] == [
        "Seen on the second gateway too.",
        "Named and early.",
    ]


def one_comment_page(comments: list[dict[str, Any]], **page_extra: Any) -> dict[str, Any]:
    return {
        "startAt": 0,
        "maxResults": 100,
        "total": len(comments),
        "comments": comments,
        **page_extra,
    }


def test_a_page_saying_last_stops_the_paging() -> None:
    body = one_comment_page([served("comments_page1")["comments"][0]], isLast=True)
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), page(body))

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [COMMENTS_PAGE_0]


def test_a_total_reached_stops_the_paging() -> None:
    body = one_comment_page([served("comments_page2")["comments"][0]])
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), page(body))

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [COMMENTS_PAGE_0]


def test_a_read_without_any_total_reads_its_two_pages() -> None:
    # No page reports a total: nothing bounds the page count, and the walk still
    # reads a second page and ends when a page holds nothing new.
    page_body = {"maxResults": 100, "comments": served("comments_page1")["comments"][:1]}
    backend = ScriptedBackend(
        page(served("issue")),
        page(served("dev_panel")),
        page(page_body),
        page(one_comment_page([])),
    )

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == ["10001"]
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [
        COMMENTS_PAGE_0,
        f"{COMMENTS_URL}?orderBy=created&startAt=1&maxResults=100",
    ]


def test_a_repeating_page_without_a_total_ends_the_read() -> None:
    # The same window, answered over and over, with no total to bound the count:
    # the read ends at the page that holds nothing new, within three requests.
    repeating = {
        "startAt": 0,
        "maxResults": 100,
        "isLast": False,
        "comments": [served("comments_page1")["comments"][0]],
    }
    backend = SamePageForever(repeating)
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    reader = JiraCloud(
        REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com"
    )

    resolved = reader.resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == ["10001"]
    assert len([url for url in backend.calls if "comment" in url]) <= 3


def test_a_comment_page_without_comments_ends_the_read() -> None:
    backend = ScriptedBackend(
        page(served("issue")), page(served("dev_panel")), page(one_comment_page([]))
    )

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert resolved.hints == ()
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [COMMENTS_PAGE_0]


class CommentSite:
    """A site serving one ticket's comments in created order, a page at a time, for the
    window asked for. ``counts`` is how many comments each page holds (the last count
    holds for every page after), ``total`` is what every page reports and the page that
    reaches it says last, and ``size`` is the page size each page reports — ``None`` for
    a site that reports none."""

    def __init__(self, counts: Sequence[int], *, total: int, size: Any = None) -> None:
        self._counts = list(counts)
        self._total = total
        self._size = size
        self._held = [
            {
                "id": str(10000 + n),
                "author": {"displayName": f"Worker {n}"},
                "created": "2026-11-01T09:00:00.000+0000",
                "updated": "2026-11-01T09:00:00.000+0000",
                "body": {
                    "type": "doc",
                    "version": 1,
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": "c"}]}],
                },
            }
            for n in range(total)
        ]
        self.calls: list[str] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        self.calls.append(url)
        if len(self.calls) == 1:
            return page(served("issue"))
        if len(self.calls) == 2:
            return refused(404)  # no development panel: the regex source stands
        start = int(parse_qs(urlsplit(url).query)["startAt"][0])
        nth = sum("comment" in asked for asked in self.calls) - 1
        window = self._held[start : start + self._counts[min(nth, len(self._counts) - 1)]]
        answer: dict[str, Any] = {
            "startAt": start,
            "total": self._total,
            "isLast": start + len(window) >= self._total,
            "comments": window,
        }
        if self._size is not None:
            answer["maxResults"] = self._size
        return page(answer)


def read_all(site: CommentSite) -> Any:
    """The ticket as read from ``site``, or a failure naming the refusal that ended the
    read: every site handed to it here serves what it says and must be read to its end."""
    try:
        return tracker(site).resolve(candidate(first_commit_at=FIRST_COMMIT))
    except JiraDataError as error:
        pytest.fail(f"a site serving what it says must be read to its end, not refused: {error}")


def test_a_site_serving_shorter_pages_than_it_was_asked_for_is_read_to_the_end() -> None:
    # The reader asks for a hundred comments a page; this site serves fifty, as its own
    # page says. The page count the total bounds is counted at the size the site serves,
    # not the size asked for, and all two hundred and fifty comments come home.
    site = CommentSite([50], total=250, size=50)

    resolved = read_all(site)

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == [str(10000 + n) for n in range(250)]
    assert [url for url in site.calls if "comment" in url] == [
        f"{COMMENTS_URL}?orderBy=created&startAt={start}&maxResults=100"
        for start in (0, 50, 100, 150, 200)
    ]


@pytest.mark.parametrize("size", [None, 0], ids=["no page size", "a page size of zero"])
def test_a_page_reporting_no_usable_size_is_bounded_by_the_count_of_the_page(size: Any) -> None:
    # A page that reports no maxResults, or one the reader cannot count by, is taken at
    # the count of the page: the walk is bounded all the same, and the site is read to
    # its end.
    site = CommentSite([50], total=250, size=size)

    resolved = read_all(site)

    assert resolved is not None
    assert len(resolved.hints) == 250


def test_the_page_count_follows_the_size_the_site_reports_however_full_the_page() -> None:
    # The count follows the page size the site reports, not what a page happens to hold:
    # a site reporting one comment a page is allowed one a comment even when a page
    # holds two, and the walk ends at the total, not at a count taken from that page.
    site = CommentSite([1, 1, 1, 1, 2, 1], total=8, size=1)

    resolved = read_all(site)

    assert resolved is not None
    assert len(resolved.hints) == 8


# --- untrusted input -------------------------------------------------------------


def test_a_body_that_is_not_json_is_the_typed_error() -> None:
    backend = ScriptedBackend(raw(200, b"<html>not json</html>"))

    with pytest.raises(JiraDataError) as raised:
        resolved_of(backend)

    assert "/rest/api/3/issue/PAY-12" in str(raised.value)
    assert "not valid JSON" in str(raised.value)


def test_an_issue_without_fields_is_the_typed_error() -> None:
    backend = ScriptedBackend(page({"id": "10010", "key": "PAY-12"}))

    with pytest.raises(JiraDataError) as raised:
        resolved_of(backend)

    assert "/rest/api/3/issue/PAY-12" in str(raised.value)


@pytest.mark.parametrize("created", ["yesterday", "2026-11-01T15:30:00.000", 1730000000])
def test_a_stamp_that_is_not_a_stamp_is_the_typed_error(created: Any) -> None:
    issue = served("issue")
    issue["fields"]["created"] = created
    backend = ScriptedBackend(page(issue), page(served("dev_panel")))

    with pytest.raises(JiraDataError) as raised:
        resolved_of(backend)

    assert "/rest/api/3/issue/PAY-12" in str(raised.value)
    assert "created" in str(raised.value)


@pytest.mark.parametrize("kind", ["list", "NoneType"])
def test_an_issue_endpoint_of_another_shape_names_its_kind(kind: str) -> None:
    body = json.dumps(["a list"]).encode("utf-8") if kind == "list" else b"null"
    backend = ScriptedBackend(Response(200, {}, body))

    with pytest.raises(
        JiraDataError,
        match=rf"^/rest/api/3/issue/PAY-12: the body is a JSON {kind}, not a dict$",
    ):
        resolved_of(backend)


def test_an_issue_whose_fields_are_not_a_mapping_is_the_typed_error() -> None:
    issue = served("issue")
    issue["fields"] = []
    backend = ScriptedBackend(page(issue))

    with pytest.raises(
        JiraDataError, match=r"^/rest/api/3/issue/PAY-12: fields is list, not a mapping$"
    ):
        resolved_of(backend)


@pytest.mark.parametrize(
    ("where", "message"),
    [
        ("id", "the object has no id field"),
        ("summary", "the object has no summary field"),
        ("status", "the object has no status field"),
        ("created", "the object has no created field"),
        ("project", "the object has no project field"),
    ],
)
def test_an_issue_missing_a_field_is_the_typed_error_naming_the_field_and_the_path(
    where: str, message: str
) -> None:
    issue = served("issue")
    if where == "id":
        del issue["id"]
        backend = ScriptedBackend(page(issue))
    else:
        del issue["fields"][where]
        backend = ScriptedBackend(page(issue), raw(404, b"{}"), page(one_comment_page([])))

    with pytest.raises(JiraDataError, match=rf"^/rest/api/3/issue/PAY-12: {message}$"):
        resolved_of(backend)


def test_a_project_without_a_key_is_the_typed_error() -> None:
    issue = served("issue")
    issue["fields"]["project"] = {"name": "Payments"}
    backend = ScriptedBackend(page(issue), raw(404, b"{}"), page(one_comment_page([])))

    with pytest.raises(
        JiraDataError, match=r"^/rest/api/3/issue/PAY-12: the object has no key field$"
    ):
        resolved_of(backend)


def test_a_status_without_a_name_is_the_typed_error() -> None:
    issue = served("issue")
    issue["fields"]["status"] = {"statusCategory": {"key": "in-progress"}}
    backend = ScriptedBackend(page(issue), raw(404, b"{}"), page(one_comment_page([])))

    with pytest.raises(
        JiraDataError, match=r"^/rest/api/3/issue/PAY-12: the object has no name field$"
    ):
        resolved_of(backend)


@pytest.mark.parametrize("ending", ["Z", "z"])
def test_a_stamp_ending_z_reads_as_its_instant_and_one_ending_z_is_refused(
    ending: str,
) -> None:
    stamp = f"2026-11-01T15:30{ending}"
    issue = served("issue")
    issue["fields"]["created"] = stamp
    backend = ScriptedBackend(page(issue), page(served("dev_panel")), page(one_comment_page([])))

    if ending == "Z":
        resolved = resolved_of(backend)
        assert resolved is not None
        assert resolved.ticket.created_at == datetime(2026, 11, 1, 15, 30, tzinfo=UTC)
    else:
        with pytest.raises(JiraDataError, match=r"created is '2026-11-01T15:30z', not a timestamp"):
            resolved_of(backend)


def test_a_key_with_a_slash_is_quoted_in_every_endpoint() -> None:
    # A configured pattern may capture whatever it is given: the key rides the URL's
    # path, so it is quoted, slash included.
    backend = ScriptedBackend(
        page(served("issue")),
        raw(404, b"{}"),
        page(one_comment_page([])),
    )
    reader = tracker(backend, link_patterns=(r"\b(X/Y-\d+)\b",))

    resolved = reader.resolve(candidate(body="see X/Y-7", title=""))

    assert resolved is not None  # the ticket reads; its key rides the URLs quoted
    urls = [call[1] for call in backend.calls]
    assert urls == [
        f"{ROOT}/issue/X%2FY-7",
        f"https://{HOST}/rest/dev-status/1.0/issue/detail"
        "?issueId=10010&applicationType=GitHub&dataType=pullrequest",
        f"{ROOT}/issue/X%2FY-7/comment?orderBy=created&startAt=0&maxResults=100",
    ]


def test_a_panel_pull_number_written_as_text_is_the_number() -> None:
    panel = served("dev_panel_other")
    pull = panel["detail"][0]["pullRequests"][0]
    pull["id"] = "5"
    pull["url"] = "https://github.com/acme/payments-core/pull/5"
    backend = ScriptedBackend(page(served("issue")), page(panel), page(one_comment_page([])))

    resolved = resolved_of(backend)

    assert resolved is not None
    assert resolved.link_sources == (DEV_PANEL_SOURCE,)
    assert resolved.ticket.dev_links == (
        DevLink("pull", None, 5, "https://github.com/acme/payments-core/pull/5"),
    )


def test_the_panel_url_quotes_the_issue_id() -> None:
    issue = served("issue")
    issue["id"] = "1/2"
    backend = ScriptedBackend(page(issue), raw(404, b"{}"), page(one_comment_page([])))

    resolved = resolved_of(backend)

    assert resolved is not None  # the panel the id names cannot be read; the regex stands
    assert backend.calls[1][1] == (
        f"https://{HOST}/rest/dev-status/1.0/issue/detail"
        "?issueId=1%2F2&applicationType=GitHub&dataType=pullrequest"
    )


def test_a_comment_page_that_is_not_json_is_the_typed_error() -> None:
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), raw(200, b"<html>"))

    with pytest.raises(
        JiraDataError, match=r"^/rest/api/3/issue/PAY-12/comment: the body is not valid JSON"
    ):
        resolved_of(backend)


def test_a_comment_that_is_not_an_object_is_the_typed_error() -> None:
    page_body = {"startAt": 0, "maxResults": 100, "total": 1, "comments": ["junk"]}
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), page(page_body))

    with pytest.raises(
        JiraDataError,
        match=r"^/rest/api/3/issue/PAY-12/comment: a comment is a JSON str, not an object$",
    ):
        resolved_of(backend)


@pytest.mark.parametrize(
    ("breaks", "message"),
    [
        ("id", "the object has no id field"),
        ({"author": {}}, "the object has no displayName field"),
        ("created", "the object has no created field"),
        ("updated", "the object has no updated field"),
        ({"created": "yesterday"}, "created is 'yesterday', not a timestamp"),
        ({"updated": 7}, "updated is 7, not a timestamp"),
    ],
)
def test_a_comment_missing_its_shape_is_the_typed_error_naming_the_comment_path(
    breaks: Any, message: str
) -> None:
    comment = served("comments_page1")["comments"][0]
    if isinstance(breaks, str):  # the key the comment does not carry at all
        comment = {k: v for k, v in comment.items() if k != breaks}
    else:
        comment = {**comment, **breaks}
    page_body = {"startAt": 0, "maxResults": 100, "total": 1, "comments": [comment]}
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), page(page_body))

    with pytest.raises(JiraDataError, match=rf"^/rest/api/3/issue/PAY-12/comment: {message}$"):
        resolved_of(backend)


class SamePageForever:
    """A backend whose comment endpoint answers with one identical page, whatever
    window it is asked for, for as long as anyone keeps asking."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self._page = answers
        self._first: list[Response] = [
            page(served("issue")),
            page(served("dev_panel")),
        ]
        self.calls: list[str] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        self.calls.append(url)
        if self._first:
            return self._first.pop(0)
        return Response(200, {}, json.dumps(self._page).encode("utf-8"))


def test_a_page_that_repeats_itself_ends_the_read() -> None:
    # A site (or a proxy that strips the query) answering every comment request with
    # the same window must not keep a resolve walking: the read ends when a page
    # holds nothing the earlier pages did not, after a bounded number of requests.
    repeating = {
        "startAt": 0,
        "maxResults": 100,
        "total": 2,
        "isLast": False,
        "comments": [served("comments_page1")["comments"][0]],
    }
    backend = SamePageForever(repeating)
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    reader = JiraCloud(
        REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com"
    )

    resolved = reader.resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == ["10001"]
    comment_calls = [url for url in backend.calls if "comment" in url]
    assert len(comment_calls) <= 3, comment_calls


class FreshPagesForever:
    """A backend whose comment endpoint answers full pages of comments the earlier
    pages did not carry, under a total far above what it will ever send."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        nth = len(self.calls)
        self.calls.append(url)
        if nth == 0:
            return page(served("issue"))
        if nth == 1:
            return page(served("dev_panel"))
        comment = {
            "id": str(9000 + nth),
            "author": {"displayName": f"Worker {nth}"},
            "created": "2026-11-02T09:00:00.000+0000",
            "updated": "2026-11-02T09:00:00.000+0000",
            "body": {"type": "doc", "version": 1, "content": []},
        }
        filler = {
            "startAt": 0,
            "maxResults": 100,
            "total": 1000,
            # far above what the backend will ever send: the pages bound is what stops it
            "isLast": False,
            "comments": [comment],
        }
        return Response(200, {}, json.dumps(filler).encode("utf-8"))


def test_the_page_count_the_total_bounds_is_the_refusal_s_line() -> None:
    # The most pages the total admits is its count over the page size, once over:
    # a page number past that is the refusal, whatever the page carries.
    class PageAfterPage:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def request(
            self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
        ) -> Response:
            nth = len(self.calls)
            self.calls.append(url)
            if nth == 0:
                return page(served("issue"))
            if nth == 1:
                return page(served("dev_panel"))
            comment = {
                "id": str(7000 + nth),
                "author": {"displayName": f"Worker {nth}"},
                "created": "2026-11-02T09:00:00.000+0000",
                "updated": "2026-11-02T09:00:00.000+0000",
                "body": {"type": "doc", "version": 1, "content": []},
            }
            filler = {
                "startAt": 0,
                "maxResults": 100,
                "total": 240,
                "isLast": False,
                "comments": [comment],
            }
            return Response(200, {}, json.dumps(filler).encode("utf-8"))

    backend = PageAfterPage()
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    reader = JiraCloud(
        REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com"
    )

    with pytest.raises(JiraDataError, match=r"^/rest/api/3/issue/PAY-12/comment:"):
        reader.resolve(candidate(first_commit_at=FIRST_COMMIT))

    comment_calls = [url for url in backend.calls if "comment" in url]
    assert len(comment_calls) == 4, comment_calls


def test_pages_beyond_the_total_a_page_reports_are_the_typed_error() -> None:
    # A total bounds the pages a read may take: a site that keeps answering fresh
    # pages past the count its own page reports is refused, naming the endpoint.
    backend = FreshPagesForever()
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    reader = JiraCloud(
        REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com"
    )

    with pytest.raises(JiraDataError, match=r"^/rest/api/3/issue/PAY-12/comment:"):
        reader.resolve(candidate(first_commit_at=FIRST_COMMIT))

    comment_calls = [url for url in backend.calls if "comment" in url]
    assert len(comment_calls) <= 12, comment_calls


def test_a_page_answering_another_window_is_read_and_the_walk_moves_on() -> None:
    # A page may answer with a window other than the one asked for: it is read for
    # the comments it holds, and the next window advances from what this reader
    # asked for - never from the page's own spelling, which a lying host controls.
    page_body = {
        "startAt": 100,
        "maxResults": 100,
        "total": 103,
        "comments": served("comments_page1")["comments"][:2],
    }
    page_two = {
        "startAt": 9,
        "maxResults": 100,
        "total": 103,
        "comments": served("comments_page1")["comments"][:3],
    }
    backend = ScriptedBackend(
        page(served("issue")),
        page(served("dev_panel")),
        page(page_body),
        page(page_two),
        page(one_comment_page([])),
    )

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [
        COMMENTS_PAGE_0,
        f"{COMMENTS_URL}?orderBy=created&startAt=2&maxResults=100",
        f"{COMMENTS_URL}?orderBy=created&startAt=5&maxResults=100",
    ]


def test_a_page_without_its_own_window_reads_from_the_requested_start() -> None:
    page_body = {
        "maxResults": 100,
        "total": 2,
        "comments": served("comments_page1")["comments"][:1],
    }
    backend = ScriptedBackend(
        page(served("issue")),
        page(served("dev_panel")),
        page(page_body),
        page(one_comment_page([])),
    )

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [
        COMMENTS_PAGE_0,
        f"{COMMENTS_URL}?orderBy=created&startAt=1&maxResults=100",
    ]


def test_a_page_saying_last_stops_even_when_its_total_is_far_above() -> None:
    page_body = {
        "startAt": 0,
        "maxResults": 100,
        "total": 500,
        "isLast": True,
        "comments": served("comments_page1")["comments"][:1],
    }
    backend = ScriptedBackend(page(served("issue")), page(served("dev_panel")), page(page_body))

    resolved = tracker(backend).resolve(candidate(first_commit_at=FIRST_COMMIT))

    assert resolved is not None
    assert [call[1] for call in backend.calls if "comment" in call[1]] == [COMMENTS_PAGE_0]


@pytest.mark.parametrize(
    ("breaks", "message"),
    [
        ({"summary": None}, "summary is a JSON NoneType, not a string"),
        ({"summary": 5}, "summary is a JSON int, not a string"),
        ({"status": 5}, "status is a JSON int, not a mapping"),
        ({"project": 5}, "project is a JSON int, not a mapping"),
    ],
)
def test_an_issue_field_of_the_wrong_shape_is_the_typed_error(
    breaks: dict[str, Any], message: str
) -> None:
    # The endpoint promises a string, and mappings that carry the status's and the
    # project's names: a host answering with a number or a null is the typed error
    # naming the path and the field, not a crash further down the run.
    issue = served("issue")
    issue["fields"].update(breaks)
    backend = ScriptedBackend(page(issue), raw(404, b"{}"), page(one_comment_page([])))

    with pytest.raises(JiraDataError, match=rf"^/rest/api/3/issue/PAY-12: {message}$"):
        resolved_of(backend)


class FreshPagesNoEnd:
    """A backend whose comment endpoint answers full pages of fresh comments with
    ``isLast`` false for as long as anyone keeps asking. Past fifty requests it
    refuses with its own sentinel: a bounded read is over before that."""

    def __init__(self, total_of: Callable[[int], int] | None) -> None:
        self._total_of = total_of
        self.calls: list[str] = []

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        nth = len(self.calls)
        self.calls.append(url)
        if nth == 0:
            return page(served("issue"))
        if nth == 1:
            return page(served("dev_panel"))
        if nth >= 50:
            raise RuntimeError("sentinel: the comment walk never ended")
        comment = {
            "id": str(6000 + nth),
            "author": {"displayName": f"Worker {nth}"},
            "created": "2026-11-02T09:00:00.000+0000",
            "updated": "2026-11-02T09:00:00.000+0000",
            "body": {"type": "doc", "version": 1, "content": []},
        }
        filler: dict[str, Any] = {
            "startAt": 0,
            "maxResults": 100,
            "isLast": False,
            "comments": [comment],
        }
        if self._total_of is not None:
            filler["total"] = self._total_of(nth)
        return Response(200, {}, json.dumps(filler).encode("utf-8"))


def _reading_forever(backend: Any) -> None:
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    reader = JiraCloud(
        REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com"
    )

    with pytest.raises(JiraDataError, match=r"^/rest/api/3/issue/PAY-12/comment:"):
        reader.resolve(candidate(first_commit_at=FIRST_COMMIT))

    # the cap's own line: the refusal lands on the walk's fortieth page, the read's
    # two other reads before it
    assert len(backend.calls) == 42, len(backend.calls)


def test_fresh_pages_without_a_total_end_before_the_sentinel() -> None:
    # Pages that never say last and report no total: nothing bounds the count, so
    # the reader bounds it itself, and the walk is over before the backend's
    # fiftieth answer.
    _reading_forever(FreshPagesNoEnd(total_of=None))


def test_fresh_pages_under_a_rising_total_end_before_the_sentinel() -> None:
    # A total that rises a page ahead of the walk lifts its count as fast as the
    # walk walks: the reader's own bound is what ends this one.
    _reading_forever(FreshPagesNoEnd(total_of=lambda nth: 200 + 100 * nth))


def test_a_comment_page_of_another_shape_is_the_typed_error() -> None:
    backend = ScriptedBackend(
        page(served("issue")),
        page(served("dev_panel")),
        page({"startAt": 0, "total": 0}),  # no comments field at all
    )

    with pytest.raises(JiraDataError) as raised:
        resolved_of(backend)

    assert "/rest/api/3/issue/PAY-12/comment" in str(raised.value)


# --- linking ---------------------------------------------------------------------


def test_link_keys_uses_the_built_in_pattern_when_nothing_is_configured() -> None:
    backend = ScriptedBackend()

    reader = tracker(backend)

    assert reader.link_keys(candidate()) == ("PAY-12",)
    assert (
        reader.link_keys(Candidate(repo=REPO, pull_number=5, title="no key", body="and none")) == ()
    )
    assert backend.calls == []  # the linking step is pure


def test_link_keys_uses_the_configured_patterns() -> None:
    reader = tracker(ScriptedBackend(), link_patterns=(r"\b(OPS-\d+)\b",))

    assert reader.link_keys(
        Candidate(repo=REPO, pull_number=5, title="ops ticket OPS-3", body="")
    ) == ("OPS-3",)


def test_project_keys_filter_and_ambiguity_hold_as_for_github_issues() -> None:
    reader = tracker(ScriptedBackend(), link_patterns=(r"\b([A-Z]+-\d+)\b",), project_keys=("PAY",))

    assert reader.link_keys(candidate(body="PAY-12 and DOC-2")) == ("PAY-12",)
    with pytest.raises(LinkAmbiguous):
        reader.link_keys(candidate(body="PAY-12 and PAY-9"))


def test_the_jira_key_pattern_is_the_documented_one() -> None:
    # Pinned literally: the adapter falls back to it, so a quietly narrowed pattern
    # would shrink the linking with it.
    assert JIRA_KEY_PATTERN == r"\b([A-Z][A-Z0-9]+-\d+)\b"


# --- transport through the real client -------------------------------------------


@pytest.mark.parametrize("status", [429, 500])
def test_a_rate_limit_or_a_server_error_is_retried(status: int) -> None:
    # The retry rides the real HttpClient: the call log shows the refused read and the
    # one after it, of the same URL.
    backend = ScriptedBackend(raw(status, b"{}"), *issue_flow(page(served("dev_panel"))))

    resolved = resolved_of(backend)

    assert resolved is not None
    assert [call[1] for call in backend.calls if call[1] == ISSUE_URL] == [ISSUE_URL, ISSUE_URL]


def test_no_credential_rides_any_url_or_header_other_than_authorization() -> None:
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))

    resolved = resolved_of(backend)

    assert resolved is not None
    for _method, url, headers in backend.calls:
        assert TOKEN not in url
        assert USER not in url
        for name, value in headers.items():
            assert TOKEN not in name and TOKEN not in value
            if name == "Authorization":
                assert value == basic_header()
            else:
                assert USER not in value


# --- the wiring: the request and the factory -------------------------------------


def jira_source_entry(source_id: str, repo: str, **tracker_extra: Any) -> dict[str, Any]:
    return source_entry(
        source_id,
        repo,
        issue_tracker={
            "type": "jira",
            "host": HOST,
            "auth": {
                "method": "basic",
                "username_env": "ASSAY_JIRA_USER",
                "token_env": "ASSAY_JIRA_TOKEN",
            },
            **tracker_extra,
        },
    )


def test_the_tracker_request_carries_the_username_of_username_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_JIRA_USER", USER)
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    config = write_config(tmp_path, [jira_source_entry("a", "acme/a")])
    seen: list[Any] = []

    def capture_tracker(tracker_cfg: Any, request: Any) -> Any:
        seen.append(request)
        return FakeTracker()

    monkeypatch.setattr(registry, "_TRACKERS", {"jira": capture_tracker})

    rc = main(["collect", "--config", str(config), "--dry-run"])

    assert rc == 0
    assert len(seen) == 1, seen
    request = seen[0]
    assert request.username == USER
    assert (request.token, request.token_name) == (TOKEN, "ASSAY_JIRA_TOKEN")


def test_an_unset_tracker_reference_is_reported_by_the_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An absent username_env is reported the way an unset token_env is: the run's
    # dry run answers no, by the reference's path, and resolves no value.
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    monkeypatch.delenv("ASSAY_JIRA_USER", raising=False)
    config = write_config(tmp_path, [jira_source_entry("a", "acme/a")])

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "a: credentials: no" in out
    assert USER not in out


def request_of(tmp_path: Path, backend: ScriptedBackend, **source_extra: Any) -> Any:
    """A ProviderRequest as a run builds it for a jira source, from a written config."""
    loaded = load_config(write_config(tmp_path, [jira_source_entry("a", REPO, **source_extra)]))
    return registry.ProviderRequest(
        source=loaded.sources[0],
        token=TOKEN,
        token_name="ASSAY_JIRA_TOKEN",
        username=USER,
        retry=RetryConfig(),
        rate_limit=RateLimitConfig(),
        backend=backend,
        sleep=lambda seconds: None,
    )


def test_the_factory_builds_the_cloud_adapter(tmp_path: Path) -> None:
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))
    request = request_of(tmp_path, backend)

    built = registry.tracker_for(IssueTrackerConfig(type="jira", host=HOST), request)

    assert isinstance(built, JiraCloud)
    resolved = built.resolve(candidate())
    assert resolved is not None
    assert resolved.link_sources == (DEV_PANEL_SOURCE,)
    assert [call[1] for call in backend.calls] == [
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]
    assert backend.calls[0][2]["Authorization"] == basic_header()


def test_the_factory_builds_the_jira_tracker_with_the_config_s_filters(
    tmp_path: Path,
) -> None:
    # project_keys keep foreign keys out of the count and link_patterns are the
    # patterns: the factory hands the tracker config over whole.
    request = request_of(
        tmp_path, ScriptedBackend(), project_keys=["PAY"], link_patterns=[r"\b([A-Z]+-\d+)\b"]
    )

    built = registry.tracker_for(
        IssueTrackerConfig(
            type="jira", host=HOST, project_keys=("PAY",), link_patterns=(r"\b([A-Z]+-\d+)\b",)
        ),
        request,
    )

    assert built is not None
    assert built.link_keys(candidate(body="PAY-12 and DOC-2")) == ("PAY-12",)


def test_the_factory_builds_the_jira_tracker_with_the_config_s_patterns(
    tmp_path: Path,
) -> None:
    # A pattern the built-in key pattern would never match: the tracker links by the
    # config's spelling alone.
    request = request_of(tmp_path, ScriptedBackend(), link_patterns=[r"\b(ops-\d+)\b"])

    built = registry.tracker_for(
        IssueTrackerConfig(type="jira", host=HOST, link_patterns=(r"\b(ops-\d+)\b",)),
        request,
    )

    assert built is not None
    assert built.link_keys(Candidate(repo=REPO, pull_number=5, title="", body="see ops-3")) == (
        "ops-3",
    )


# --- a closing reference names no jira ticket -------------------------------------


def test_a_closing_reference_beside_a_jira_key_shadows_nothing() -> None:
    # `Closes #12` is GitHub's spelling of an issue. Jira reads a bare number at the
    # issue endpoint as an issue's id - another ticket - so the jira tracker links by
    # its patterns alone: a pull naming both links the Jira key, and the site is asked
    # for that ticket and for no other.
    backend = ScriptedBackend(*issue_flow(page(served("dev_panel"))))
    reader = tracker(backend)
    both = candidate(body="Closes #12\n\nAlso tracks PAY-12.")

    assert reader.link_keys(both) == ("PAY-12",)
    resolved = reader.resolve(both)

    assert resolved is not None
    assert resolved.ticket.key == "PAY-12"
    assert resolved.ticket.title == "Refund lag after a timed-out charge"
    assert resolved.link_sources == (DEV_PANEL_SOURCE,)
    assert [call[1] for call in backend.calls] == [
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]


@pytest.mark.parametrize(
    "reference", ["Closes #12", "fixes: #12", "Resolved acme/payments-core#12"]
)
def test_a_closing_reference_alone_links_no_jira_ticket(reference: str) -> None:
    # A pull of a repository that tracked its work in GitHub issues before Jira says
    # `Closes #12` and names no key, in any of the keyword's spellings: it links
    # nothing, and never reaches the site.
    backend = ScriptedBackend()
    reader = tracker(backend)
    alone = Candidate(repo=REPO, pull_number=5, title="Fix refund lag", body=reference)

    assert reader.link_keys(alone) == ()
    assert reader.resolve(alone) is None
    assert backend.calls == []


def test_the_jira_client_is_built_with_the_config_s_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_JIRA_USER", USER)
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    backend = ScriptedBackend(raw(500, b"nope"))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(tmp_path, [jira_source_entry("a", "acme/a")], retry={"max_attempts": 1})

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    assert len(backend.calls) == 1


def test_the_jira_client_is_built_with_the_config_s_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_JIRA_USER", USER)
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    backend = ScriptedBackend(refused(429, {"Retry-After": "100"}))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(
        tmp_path, [jira_source_entry("a", "acme/a")], rate_limit={"max_wait": "1s"}
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 3


def test_the_jira_client_sleeps_through_the_run_s_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_JIRA_USER", USER)
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: sleeps.append(seconds))
    backend = ScriptedBackend(raw(500, b"nope"), page(served("myself")))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_PROVIDERS", {"github": lambda request: FakeSource()})
    config = write_config(tmp_path, [jira_source_entry("a", "acme/a")])

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert len(sleeps) >= 1, sleeps


def test_the_factory_falls_back_to_the_source_s_pull_links(tmp_path: Path) -> None:
    request = request_of(tmp_path, ScriptedBackend())

    built = registry.tracker_for(
        IssueTrackerConfig(type="jira", host=HOST),
        replace(request, source=replace(request.source, pull_links=(r"\b(OPS-\d+)\b",))),
    )

    assert built is not None
    assert built.link_keys(Candidate(repo=REPO, pull_number=5, title="OPS-3", body="")) == (
        "OPS-3",
    )


# --- the run and the pipeline ----------------------------------------------------


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


@pytest.fixture
def catalog(tmp_path: Path) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog") as opened:
        yield opened


def jira_effective(**source_extra: Any) -> Any:
    return make_effective(issue_tracker=IssueTrackerConfig(type="jira", host=HOST), **source_extra)


def land_keyed(history: History, number: int, title: str) -> None:
    """Merge pull ``number`` and give it the title the host would have it carry, with a
    first commit at the instant the fixtures' comments are cut against."""
    landed = history.land(number)
    pull = landed.pull
    merge = pull.merge_commit_sha
    assert merge is not None  # a merged pull carries the commit its trees rebuild
    commit = Commit(merge, (pull.base_sha,), FIRST_COMMIT, FIRST_COMMIT, f"pull {number}")
    history.source.add_pull(
        replace(pull, title=title),
        files=landed.files,
        commits=[commit],
        merge_base=landed.merge_base,
    )


def jira_tracker(backend: ScriptedBackend) -> JiraCloud:
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=None,
        token_name="ASSAY_JIRA_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=time.time,
        sleep=lambda seconds: None,
        rng=lambda: 0.5,
    )
    return JiraCloud(REPO, client, host=HOST, username=USER, token=TOKEN, source_host="github.com")


def test_a_jira_source_collects_its_ticket_and_its_hints(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_keyed(history, 5, "Fix refund lag PAY-12")  # the panel fixture holds pull 5
    backend = ScriptedBackend(
        page(served("myself")),
        *issue_flow(page(served("dev_panel"))),
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(5)),
        tmp_path,
        effective=jira_effective(),
        tracker=jira_tracker(backend),
    )

    assert result.records == ("github:acme/payments-core:5",)
    assert [call[1] for call in backend.calls] == [
        MYSELF_URL,  # the probe: once per run, before the first candidate links
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]
    record = record_of(catalog, 5)
    assert record.tracker == TrackerInfo(
        kind="jira",
        host=HOST,
        ticket_id="PAY-12",
        ticket_created_at=TICKET_CREATED,
        statement_source="ticket",
        link_sources=(DEV_PANEL_SOURCE,),
    )
    assert catalog.get_blob(record.problem_statement_ref) == build_statement(
        "Refund lag after a timed-out charge", TICKET_BODY, catalog.canary_id
    ).encode("utf-8")
    assert record.hints_ref is not None
    assert catalog.get_blob(record.hints_ref) == (
        b"Seen on the second gateway too.\n\nNamed and early."
    )


def test_a_ticket_whose_document_carries_a_node_typed_by_an_array_is_read(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # One odd ticket must not end the run. A description and a comment whose document
    # carries an array or an object where a node's type belongs read as the text of
    # that node's content, and the pull is admitted with the statement of the ticket.
    land_keyed(history, 5, "Fix refund lag PAY-12")
    issue = served("issue")
    issue["fields"]["description"]["content"].append({"type": [], "content": []})
    first_page = served("comments_page1")
    first_page["comments"][0]["body"]["content"][0]["content"].append({"type": {}})
    backend = ScriptedBackend(
        page(served("myself")),
        page(issue),
        page(served("dev_panel")),
        page(first_page),
        page(served("comments_page2")),
    )

    try:
        result = run_once(
            history,
            catalog,
            FakeTestRunner(good(5)),
            tmp_path,
            effective=jira_effective(),
            tracker=jira_tracker(backend),
        )
    except Exception as error:  # noqa: BLE001 - any abort here is the bug, not the assertion
        pytest.fail(f"a node typed by an array must be read, not abort the run: {error!r}")

    assert result.records == ("github:acme/payments-core:5",)
    record = record_of(catalog, 5)
    assert catalog.get_blob(record.problem_statement_ref) == build_statement(
        "Refund lag after a timed-out charge", TICKET_BODY, catalog.canary_id
    ).encode("utf-8")
    assert record.hints_ref is not None
    assert catalog.get_blob(record.hints_ref) == (
        b"Seen on the second gateway too.\n\nNamed and early."
    )


def test_a_pull_linking_no_key_skips_and_never_reaches_the_host(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_keyed(history, 1, "Fix refund lag PAY-12")
    land_keyed(history, 2, "No ticket mentioned here")
    backend = ScriptedBackend(
        page(served("myself")),
        *issue_flow(page(served("dev_panel"))),
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=jira_effective(),
        tracker=jira_tracker(backend),
    )

    decision = decision_of(catalog, 2)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "no_linked_ticket",
        "gate",
    )
    assert result.records == ("github:acme/payments-core:1",)
    assert len([call for call in backend.calls if call[1] == MYSELF_URL]) == 1


def test_a_closing_reference_shadows_no_key_and_names_no_ticket_in_a_run(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A repository that tracked its work in GitHub issues before Jira has pulls that
    # still say `Closes #12`. Beside a Jira key it shadows nothing: the record's ticket
    # is that key's. Alone it links nothing: the pull skips as no_linked_ticket, where
    # the bare number, read as an issue's id, built the statement of another ticket.
    land_keyed(history, 1, "Closes #12: fix refund lag PAY-12")
    land_keyed(history, 2, "Closes #12")
    # The site and the runner are scripted for both pulls, should the second ever link.
    backend = ScriptedBackend(
        page(served("myself")),
        *issue_flow(page(served("dev_panel"))),
        *issue_flow(page(served("dev_panel"))),
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner([*good(1), *good(1)]),
        tmp_path,
        effective=jira_effective(),
        tracker=jira_tracker(backend),
    )

    assert result.records == ("github:acme/payments-core:1",)
    decision = decision_of(catalog, 2)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "no_linked_ticket",
        "gate",
    )
    record = record_of(catalog, 1)
    assert record.tracker.ticket_id == "PAY-12"
    assert record.tracker.link_sources == (REGEX_SOURCE,)  # the panel holds pull 5, not 1
    assert [call[1] for call in backend.calls] == [
        MYSELF_URL,
        ISSUE_URL,
        PANEL_URL,
        COMMENTS_PAGE_0,
        COMMENTS_PAGE_2,
    ]


def test_two_counting_keys_are_link_ambiguous(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_keyed(history, 1, "PAY-4 and PAY-9 at once")
    backend = ScriptedBackend(page(served("myself")))

    result = run_once(
        history,
        catalog,
        FakeTestRunner([]),
        tmp_path,
        effective=jira_effective(),
        tracker=jira_tracker(backend),
    )

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "link_ambiguous",
        "gate",
    )
    assert result.records == ()
    assert [call[1] for call in backend.calls] == [MYSELF_URL]


def test_an_inaccessible_issue_skips_the_pull(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_keyed(history, 1, "Fix refund lag PAY-12")
    backend = ScriptedBackend(page(served("myself")), raw(403, b'{"message": "restricted"}'))

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=jira_effective(),
        tracker=jira_tracker(backend),
    )

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code) == ("skipped", "no_linked_ticket")
    assert result.records == ()
    assert [call[1] for call in backend.calls] == [MYSELF_URL, ISSUE_URL]


# --- the run through run_collect -------------------------------------------------


def refused_probe_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *answers: Response,
) -> int:
    """A run over a config whose jira tracker's probe is refused; the exit code. The
    run's output must carry neither credential value."""
    monkeypatch.setenv("ASSAY_JIRA_USER", USER)
    monkeypatch.setenv("ASSAY_JIRA_TOKEN", TOKEN)
    config = write_config(tmp_path, [jira_source_entry("a", "acme/a")])
    backend = ScriptedBackend(*answers)

    def seed_provider(request: Any) -> SourceProvider:
        # The provider is built at preparation; its listing is walked only after the
        # probe, so a refused probe reaches no pull of it.
        return FakeSource()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": seed_provider})
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)

    code = main(["collect", "--config", str(config)])
    captured = capsys.readouterr()
    assert USER not in captured.out + captured.err
    assert TOKEN not in captured.out + captured.err
    return code


def test_a_401_on_the_probe_aborts_with_nothing_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code = refused_probe_run(tmp_path, monkeypatch, capsys, raw(401, b'{"message": "no"}'))

    assert code == 2
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_record("github:acme/a:1") is None
        assert catalog.get_decision("github:acme/a:1") is None
        assert catalog.get_watermark("a") is None


def test_a_credential_reaches_no_output_when_the_site_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code = refused_probe_run(tmp_path, monkeypatch, capsys, *[raw(500, b"nope") for _ in range(6)])

    assert code == 2  # every retry is exhausted; the values rode no line of the output
