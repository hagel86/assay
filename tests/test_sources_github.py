"""GitHub adapter: listing merged pulls, reading a pull and its files (COLLECTOR 3)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.sources import GitHubDataError, GitHubSource
from assay.sources.base import PullRequest
from assay.transport import HttpClient, HttpStatusError, RateLimiters, Response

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


PULL_7 = "https://api.github.com/repos/acme/payments-core/pulls/7"
FILES_7 = PULL_7 + "/files?per_page=100"
ENTERPRISE_7 = "https://github.example.com/api/v3/repos/acme/payments-core/pulls/7"


def source_for(
    pages: dict[str, Response], *, host: str = "", api_base: str = ""
) -> tuple[GitHubSource, FakeBackend]:
    """A source over the given URL -> Response map, with the client make_source builds."""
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
    return GitHubSource(REPO, client, host=host, api_base=api_base, page_size=2), backend


def page(name: str) -> Response:
    """A 200 response carrying a fixture."""
    return Response(200, {}, (FIXTURES / name).read_bytes())


def rewritten(name: str, change: Callable[[Any], None]) -> Response:
    """A 200 response carrying the fixture after ``change`` edited its parsed JSON."""
    payload = json.loads((FIXTURES / name).read_bytes())
    change(payload)
    return Response(200, {}, json.dumps(payload).encode())


def pull_or_error(source: GitHubSource, number: int) -> PullRequest | GitHubDataError:
    """What ``source.get_pull`` returned, or the GitHubDataError it raised."""
    try:
        return source.get_pull(number)
    except GitHubDataError as error:
        return error


def test_with_an_older_since_the_listing_needs_the_last_page() -> None:
    # Page 2 ends with a pull last updated 2026-11-18T09:30:05Z, after ``since``: the last page
    # may still hold a pull merged at or after it.
    source, backend = make_source()
    pulls = list(source.list_merged_pulls(at("2026-11-15T00:00:00Z")))
    assert backend.calls == PAGES
    assert [pull.number for pull in pulls] == [28, 29, 31]


def test_get_diff_reads_the_files_listing() -> None:
    raw = json.loads((FIXTURES / "files_pull_7.json").read_bytes())
    source, backend = source_for({FILES_7: page("files_pull_7.json")})
    files = source.get_diff(7)
    assert backend.calls == [FILES_7]
    assert backend.sent[0].get("Accept") == "application/vnd.github+json"
    assert len(files) == len(raw)
    assert {"added", "modified", "removed", "renamed"} <= {file.status for file in files}
    for file, entry in zip(files, raw, strict=True):
        assert (file.status, file.path) == (entry["status"], entry["filename"])
        assert (file.after_blob, file.before_blob) == (entry["sha"], "")
        assert file.diff == entry.get("patch")
        assert file.previous_filename == entry.get("previous_filename")
        assert file.is_binary == ("patch" not in entry)
    assert [file.path for file in files if file.previous_filename] == [
        "src/assay/refunds/backoff.py"
    ]
    assert [file.path for file in files if file.is_binary] == ["docs/architecture.png"]


def test_get_diff_rejects_a_file_status_it_cannot_read() -> None:
    def to_copied(payload: Any) -> None:
        payload[1]["status"] = "copied"

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", to_copied)})
    with pytest.raises(GitHubDataError) as info:
        source.get_diff(7)
    assert str(info.value) == (
        "/repos/acme/payments-core/pulls/7/files: "
        "file status 'copied' is not one of added, modified, removed, renamed, changed"
    )


def test_get_diff_returns_a_mode_only_change_instead_of_failing_the_whole_listing() -> None:
    def to_mode_only(payload: Any) -> None:
        entry = payload[1]
        entry["status"] = "changed"
        for key in ("patch", "additions", "deletions"):
            entry.pop(key, None)

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", to_mode_only)})
    try:
        files = source.get_diff(7)
    except GitHubDataError as error:
        pytest.fail(f"the whole listing failed: {error}")

    assert [file.status for file in files] == ["added", "changed", "removed", "renamed", "added"]
    assert files[1].path == "src/assay/refunds/client.py"
    assert files[1].diff is None
    assert files[1].previous_filename is None


@pytest.mark.parametrize("missing", ["absent", "null", "empty"])
def test_get_diff_rejects_a_renamed_file_without_its_old_name(missing: str) -> None:
    def drop_previous(payload: Any) -> None:
        assert payload[3]["status"] == "renamed"
        if missing == "absent":
            del payload[3]["previous_filename"]
        else:
            payload[3]["previous_filename"] = None if missing == "null" else ""

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", drop_previous)})
    with pytest.raises(GitHubDataError) as info:
        source.get_diff(7)
    assert str(info.value) == (
        "/repos/acme/payments-core/pulls/7/files: "
        "renamed file 'src/assay/refunds/backoff.py' has no previous_filename"
    )


def test_get_diff_rejects_a_renamed_file_whose_old_name_is_its_new_one() -> None:
    def same_name(payload: Any) -> None:
        payload[3]["previous_filename"] = payload[3]["filename"]

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", same_name)})
    with pytest.raises(GitHubDataError) as info:
        source.get_diff(7)
    assert str(info.value) == (
        "/repos/acme/payments-core/pulls/7/files: "
        "renamed file 'src/assay/refunds/backoff.py' is renamed to its own name"
    )


def test_get_pull_reads_the_pull_object() -> None:
    raw = json.loads((FIXTURES / "pull_7.json").read_bytes())
    source, backend = source_for({PULL_7: page("pull_7.json")})
    pull = pull_or_error(source, 7)
    assert isinstance(pull, PullRequest)
    assert backend.calls == [PULL_7]
    assert backend.sent[0].get("Accept") == "application/vnd.github+json"
    assert pull.number == 7
    assert pull.title == "Retry a timed-out refund at most once"
    assert pull.created_at == at("2026-10-02T09:14:23Z")
    assert pull.updated_at == at("2026-10-02T15:47:36Z")
    assert pull.body == ""
    assert (pull.base_sha, pull.head_sha) == (raw["base"]["sha"], raw["head"]["sha"])
    assert pull.merge_commit_sha == "7c1e5a9b3d8f0264a9e3c7b1d5f8034792b6d0e4"
    assert (pull.head_ref, pull.base_ref) == ("fix/refund-retry", "main")
    assert pull.is_merged
    assert pull.merged_at == at("2026-10-02T15:47:31Z")


def test_a_listing_entry_without_merged_at_is_rejected() -> None:
    def without_merged_at(payload: Any) -> None:
        del next(pull for pull in payload if pull["number"] == 31)["merged_at"]

    first = rewritten("pulls_closed_page1.json", without_merged_at)
    source, _ = source_for({FIRST_PAGE: first})
    with pytest.raises(GitHubDataError) as info:
        list(source.list_merged_pulls(None))
    assert str(info.value) == "/repos/acme/payments-core/pulls: pull 31 has no merged_at field"


def test_get_pull_rejects_a_pull_without_merged_at() -> None:
    def without_merged_at(payload: Any) -> None:
        del payload["merged_at"]

    source, _ = source_for({PULL_7: rewritten("pull_7.json", without_merged_at)})
    with pytest.raises(GitHubDataError) as info:
        source.get_pull(7)
    assert str(info.value) == "/repos/acme/payments-core/pulls/7: pull 7 has no merged_at field"


def test_get_pull_accepts_a_null_merged_at() -> None:
    def never_merged(payload: Any) -> None:
        payload["merged_at"] = None

    source, _ = source_for({PULL_7: rewritten("pull_7.json", never_merged)})
    pull = pull_or_error(source, 7)
    assert isinstance(pull, PullRequest)
    assert pull.is_merged is False


@pytest.mark.parametrize(
    ("host", "url"),
    [("", PULL_7), ("github.com", PULL_7), ("github.example.com", ENTERPRISE_7)],
)
def test_get_pull_requests_the_pull_on_the_host(host: str, url: str) -> None:
    pull_page = page("pull_7.json")
    source, backend = source_for({PULL_7: pull_page, ENTERPRISE_7: pull_page}, host=host)
    pull = pull_or_error(source, 7)
    assert backend.calls == [url]
    assert isinstance(pull, PullRequest)


# the configured API base (E3): a GHE root that is not the host plus /api/v3


API_BASE = "https://ghe.example/api/v3"
API_BASE_PULL_7 = f"{API_BASE}/repos/{REPO}/pulls/7"


def test_an_api_base_url_is_the_root_of_the_requests() -> None:
    pull_page = page("pull_7.json")
    source, backend = source_for({API_BASE_PULL_7: pull_page}, api_base=API_BASE)

    pull = pull_or_error(source, 7)

    assert backend.calls == [API_BASE_PULL_7]
    assert isinstance(pull, PullRequest)


def test_the_api_base_replaces_the_host_default_entirely() -> None:
    # The host default would be https://github.example.com/api/v3; the configured base
    # stands alone, with nothing appended.
    pull_page = page("pull_7.json")
    root = "https://ghe.example/internal/api"
    source, backend = source_for(
        {f"{root}/repos/{REPO}/pulls/7": pull_page}, host="github.example.com", api_base=root
    )

    pull = pull_or_error(source, 7)

    assert backend.calls == [f"{root}/repos/{REPO}/pulls/7"]
    assert isinstance(pull, PullRequest)


def test_an_api_base_request_carries_the_token_only_in_the_authorization_header() -> None:
    pull_page = page("pull_7.json")
    source, backend = source_for({API_BASE_PULL_7: pull_page}, api_base=API_BASE)

    pull = pull_or_error(source, 7)
    assert isinstance(pull, PullRequest)

    assert backend.sent[0]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in backend.calls[0]


def test_an_api_base_error_names_no_token() -> None:
    not_found = Response(404, {}, b'{"message": "Not Found"}')
    source, backend = source_for({API_BASE_PULL_7: not_found}, api_base=API_BASE)

    with pytest.raises(HttpStatusError) as info:
        source.get_pull(7)

    assert backend.calls == [API_BASE_PULL_7]
    assert str(info.value).startswith(f"GET ghe.example{urlsplit(API_BASE_PULL_7).path} ")
    assert TOKEN not in str(info.value)
    assert TOKEN not in repr(info.value)


def test_a_404_on_the_pull_is_the_transport_error_unchanged() -> None:
    not_found = Response(404, {}, b'{"message": "Not Found"}')
    source, backend = source_for({PULL_7: not_found})
    with pytest.raises(HttpStatusError) as info:
        source.get_pull(7)
    assert backend.calls == [PULL_7]
    assert info.value.status == 404


def test_listing_stops_on_the_last_updated_at_of_the_page() -> None:
    # Page 2 starts with a pull updated after ``since`` (29 at 09:30:10Z) and ends with one
    # updated before it (28 at 09:30:05Z). Only the last updated_at may end the listing.
    source, backend = make_source()
    pulls = list(source.list_merged_pulls(at("2026-11-18T09:30:07Z")))
    assert backend.calls == PAGES[:2]
    assert [pull.number for pull in pulls] == [31]


def test_a_page_ending_at_since_is_not_the_last_page() -> None:
    # Page 2's last updated_at equals ``since``; a later page may still hold a merge at or after it.
    source, backend = make_source()
    pulls = list(source.list_merged_pulls(at("2026-11-18T09:30:05Z")))
    assert backend.calls == PAGES
    assert [pull.number for pull in pulls] == [31]


def test_listing_stops_on_updated_at_not_merged_at() -> None:
    # Drop the unmerged last row on page 1 so the stop rule is judged on page 2, whose last pull
    # merged before ``since`` but was updated after it.
    def only_merged(payload: Any) -> None:
        payload[:] = [pull for pull in payload if pull["merged_at"] is not None]

    first = rewritten("pulls_closed_page1.json", only_merged)
    pages = {
        FIRST_PAGE: Response(200, {"Link": f'<{PAGES[1]}>; rel="next"'}, first.body),
        PAGES[1]: Response(
            200,
            {"Link": f'<{PAGES[2]}>; rel="next"'},
            (FIXTURES / "pulls_closed_page2.json").read_bytes(),
        ),
        PAGES[2]: page("pulls_closed_page3.json"),
    }
    source, backend = source_for(pages)
    pulls = list(source.list_merged_pulls(at("2026-11-18T09:30:03Z")))
    assert backend.calls == PAGES
    assert [pull.number for pull in pulls] == [31]


def test_a_null_patch_is_not_a_binary_file() -> None:
    def null_patch(payload: Any) -> None:
        payload[0]["patch"] = None

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", null_patch)})
    files = source.get_diff(7)
    assert files
    assert files[0].is_binary is False
    assert files[0].diff is None


def test_a_pull_without_a_merge_commit_sha_key_reads_as_none() -> None:
    # C4 maps merge_commit_sha None to kind=unknown, so a missing key is data, not an error.
    def without_sha(payload: Any) -> None:
        del payload["merge_commit_sha"]

    source, _ = source_for({PULL_7: rewritten("pull_7.json", without_sha)})
    pull = pull_or_error(source, 7)
    assert isinstance(pull, PullRequest)
    assert pull.merge_commit_sha is None


def test_a_listing_error_names_the_path_and_not_the_query_string() -> None:
    def without_merged_at(payload: Any) -> None:
        del payload[0]["merged_at"]

    source, _ = source_for({FIRST_PAGE: rewritten("pulls_closed_page1.json", without_merged_at)})
    with pytest.raises(GitHubDataError) as info:
        list(source.list_merged_pulls(None))
    message = str(info.value)
    assert "/repos/acme/payments-core/pulls" in message
    assert "?" not in message
    assert "per_page" not in message


def test_a_files_error_names_the_path_and_not_the_query_string() -> None:
    def to_copied(payload: Any) -> None:
        payload[0]["status"] = "copied"

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", to_copied)})
    with pytest.raises(GitHubDataError) as info:
        source.get_diff(7)
    message = str(info.value)
    assert "/repos/acme/payments-core/pulls/7/files" in message
    assert "?" not in message


def test_an_invalid_json_error_names_the_path_and_not_the_query_string() -> None:
    source, _ = source_for({FILES_7: Response(200, {}, b"not json")})
    with pytest.raises(GitHubDataError) as info:
        source.get_diff(7)
    message = str(info.value)
    assert "/repos/acme/payments-core/pulls/7/files" in message
    assert "per_page" not in message


def test_a_higher_numbered_pull_that_merged_earlier_comes_first() -> None:
    # Order is by merge time, then number: 40 merged before 5, so [40, 5], not [5, 40].
    def renumber(payload: Any) -> None:
        payload[0]["number"] = 5  # merged 2026-11-10
        payload[1]["number"] = 40  # merged 2026-11-05

    source, _ = source_for({FIRST_PAGE: rewritten("pulls_closed_page3.json", renumber)})
    assert [pull.number for pull in source.list_merged_pulls(None)] == [40, 5]


def test_get_diff_follows_the_link_header_to_the_next_page() -> None:
    def one_more_file(payload: Any) -> None:
        del payload[1:]
        payload[0]["filename"] = "src/assay/refunds/extra.py"
        payload[0]["status"] = "added"

    second = f"{FILES_7}&page=2"
    first_page = Response(
        200,
        {"Link": f'<{second}>; rel="next"'},
        (FIXTURES / "files_pull_7.json").read_bytes(),
    )
    source, backend = source_for(
        {FILES_7: first_page, second: rewritten("files_pull_7.json", one_more_file)}
    )
    files = source.get_diff(7)
    assert backend.calls == [FILES_7, second]
    assert len(files) == 6
    assert files[-1].path == "src/assay/refunds/extra.py"


def test_a_file_that_is_not_renamed_has_no_previous_filename() -> None:
    def stale_previous_name(payload: Any) -> None:
        for entry in payload:  # added, modified and removed files carry a stale name
            entry.setdefault("previous_filename", "src/assay/refunds/old_name.py")

    source, _ = source_for({FILES_7: rewritten("files_pull_7.json", stale_previous_name)})
    files = source.get_diff(7)
    assert [file.status for file in files] == ["added", "modified", "removed", "renamed", "added"]
    assert [file.previous_filename for file in files] == [
        None,
        None,
        None,
        "src/assay/refunds/delay.py",
        None,
    ]


def test_get_pull_errors_name_the_path_without_the_host() -> None:
    source, _ = source_for(
        {ENTERPRISE_7: Response(200, {}, b"not json")}, host="github.example.com"
    )
    with pytest.raises(GitHubDataError) as info:
        source.get_pull(7)
    message = str(info.value)
    assert message.startswith(
        "/api/v3/repos/acme/payments-core/pulls/7: the body is not valid JSON"
    )
    assert "github.example.com" not in message
    assert "https://" not in message
