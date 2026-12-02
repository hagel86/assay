"""GitHub adapter: commits, merge base, file contents and clone URL (COLLECTOR 3)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from assay.sources import GitHubDataError, GitHubSource, MergeBase, PullRequest
from assay.transport import HttpClient, HttpStatusError, RateLimiters, Response

REPO = "acme/payments-core"
ROOT = "https://api.github.com/repos/acme/payments-core"
TOKEN = "tok-9f3Qx7LmZ2"
BASE_REPORTED = "ba5e" * 10
WHEN = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def sha(n: int) -> str:
    return f"{n:040x}"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeGitHub:
    """A tiny GitHub: commits by sha, a compare status per merge sha, commit lists per pull."""

    def __init__(self) -> None:
        self.commits: dict[str, tuple[tuple[str, ...], str]] = {}
        self.compare: dict[str, str | None] = {}
        self.pull_commits: dict[int, list[str]] = {}
        self.calls: list[str] = []
        self.sent: list[dict[str, str]] = []
        self.extra: dict[str, Response] = {}

    def add(self, commit_sha: str, parents: tuple[str, ...], message: str) -> str:
        self.commits[commit_sha] = (parents, message)
        return commit_sha

    def commit_json(self, commit_sha: str) -> dict[str, Any]:
        parents, message = self.commits[commit_sha]
        return {
            "sha": commit_sha,
            "parents": [{"sha": parent} for parent in parents],
            "commit": {
                "message": message,
                "author": {"date": "2026-11-18T09:00:00Z"},
                "committer": {"date": "2026-11-18T09:05:00Z"},
            },
        }

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        self.calls.append(url)
        self.sent.append(dict(headers))
        if url in self.extra:
            return self.extra[url]
        path = url.removeprefix(ROOT)
        if path.startswith("/commits/"):
            commit_sha = path.removeprefix("/commits/")
            if commit_sha not in self.commits:
                return Response(404, {}, b'{"message": "No commit found"}')
            return Response(200, {}, json.dumps(self.commit_json(commit_sha)).encode())
        if path.startswith("/compare/"):
            merge_sha = path.removeprefix("/compare/").split("...")[0]
            status = self.compare.get(merge_sha, "ahead")
            return Response(200, {}, json.dumps({"status": status}).encode())
        for number, shas in self.pull_commits.items():
            if path == f"/pulls/{number}/commits?per_page=100":
                listing = [self.commit_json(commit_sha) for commit_sha in shas]
                return Response(200, {}, json.dumps(listing).encode())
        raise AssertionError(f"no response scripted for {url}")


def make_source(github: FakeGitHub, *, host: str = "", token: str | None = TOKEN) -> GitHubSource:
    clock = FakeClock()
    client = HttpClient(
        github,
        limiters=RateLimiters(),
        token=token,
        token_name="GITHUB_TOKEN",
        clock=clock.time,
        sleep=clock.sleep,
        rng=lambda: 0.5,
    )
    return GitHubSource(REPO, client, host=host)


def make_pull(merge_commit_sha: str | None, *, base_ref: str = "main") -> PullRequest:
    return PullRequest(
        number=7,
        title="Retry a timed-out refund at most once",
        body="",
        head_ref="fix/refund-retry",
        base_ref=base_ref,
        base_sha=BASE_REPORTED,
        head_sha=sha(900),
        merge_commit_sha=merge_commit_sha,
        created_at=WHEN,
        updated_at=WHEN,
        merged_at=None if merge_commit_sha is None else WHEN,
        is_merged=merge_commit_sha is not None,
    )


def resolve(github: FakeGitHub, merge_commit_sha: str | None, **kw: Any) -> MergeBase:
    return make_source(github).resolve_merge_base(make_pull(merge_commit_sha, **kw))


def rebased_pull(github: FakeGitHub, messages: list[str]) -> tuple[list[str], str]:
    """Land ``messages`` as new commits on top of base 1 (so each gets a fresh sha), and list
    the pull's own commits (other shas, same messages) as GitHub would. Returns the landed
    shas oldest first and the sha of the newest."""
    github.add(sha(1), (sha(0),), "base")
    landed: list[str] = []
    parent = sha(1)
    for index, message in enumerate(messages):
        parent = github.add(sha(10 + index), (parent,), message)
        landed.append(parent)
    own = [github.add(sha(500 + i), (sha(1),), message) for i, message in enumerate(messages)]
    github.pull_commits[7] = own
    return landed, landed[-1]


# --- resolve_merge_base (the C4 ruling) ---


def test_a_two_parent_merge_is_kind_merge_with_the_first_parent_as_base() -> None:
    github = FakeGitHub()
    github.add(sha(2), (sha(1),), "an older commit on main")
    github.add(sha(3), (sha(2), sha(900)), "Merge pull request #7")
    result = resolve(github, sha(3))
    assert result.kind == "merge"
    assert result.base_commit == sha(2)
    assert result.landed == (sha(3),)
    assert result.base_sha_reported == BASE_REPORTED


def test_a_three_commit_rebase_has_the_parent_of_the_earliest_landed_commit_as_base() -> None:
    github = FakeGitHub()
    landed, newest = rebased_pull(github, ["add the retry", "cap the retries", "document it"])
    result = resolve(github, newest)
    assert result.kind == "rebase"
    assert result.base_commit == sha(1)  # not the merge sha's first parent, landed[1]
    assert result.base_commit != github.commits[newest][0][0]
    assert result.landed == tuple(landed)
    assert result.base_sha_reported == BASE_REPORTED


def test_a_rebase_walks_the_first_parent_through_a_two_parent_commit() -> None:
    """A mid-chain merge must not divert the walk onto parents[-1]."""
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(99), (sha(0),), "an unrelated side commit")
    first = github.add(sha(10), (sha(1),), "add the retry")
    middle = github.add(sha(11), (first, sha(99)), "cap the retries")
    newest = github.add(sha(12), (middle,), "document it")
    github.pull_commits[7] = [
        github.add(sha(500), (sha(1),), "add the retry"),
        github.add(sha(501), (sha(1),), "cap the retries"),
        github.add(sha(502), (sha(1),), "document it"),
    ]
    result = resolve(github, newest)
    assert result.kind == "rebase"
    assert result.base_commit == sha(1)
    assert result.landed == (first, middle, newest)


def test_a_single_commit_squash_is_kind_squash_with_the_first_parent_as_base() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(2), (sha(1),), "Retry a timed-out refund at most once (#7)")
    github.pull_commits[7] = [github.add(sha(500), (sha(1),), "wip: retry")]
    result = resolve(github, sha(2))
    assert result.kind == "squash"
    assert result.base_commit == sha(1)
    assert result.landed == (sha(2),)
    assert result.base_sha_reported == BASE_REPORTED


def test_a_null_merge_commit_sha_is_kind_unknown_without_a_base_commit() -> None:
    github = FakeGitHub()
    result = resolve(github, None)
    assert result.kind == "unknown"
    assert result.base_commit is None
    assert result.landed == ()
    assert result.base_sha_reported == BASE_REPORTED
    assert github.calls == []


def test_the_reported_base_sha_is_never_the_base_commit() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(2), (sha(1),), "squashed (#7)")
    github.pull_commits[7] = [github.add(sha(500), (sha(1),), "wip")]
    result = resolve(github, sha(2))
    assert result.base_commit is not None
    assert result.base_commit != BASE_REPORTED
    assert result.base_sha_reported == BASE_REPORTED


@pytest.mark.parametrize("parents", [(sha(1), sha(2), sha(3)), ()])
def test_a_commit_with_no_parent_or_more_than_two_is_kind_unknown(
    parents: tuple[str, ...],
) -> None:
    github = FakeGitHub()
    github.add(sha(4), parents, "an octopus merge or a root commit")
    result = resolve(github, sha(4))
    assert (result.kind, result.base_commit, result.landed) == ("unknown", None, ())
    assert result.base_sha_reported == BASE_REPORTED


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_a_commit_that_is_not_on_the_target_branch_is_kind_unknown(status: str) -> None:
    github = FakeGitHub()
    github.add(sha(2), (sha(1),), "squashed (#7)")
    github.compare[sha(2)] = status
    result = resolve(github, sha(2))
    assert (result.kind, result.base_commit, result.landed) == ("unknown", None, ())
    assert result.base_sha_reported == BASE_REPORTED


def test_a_base_ref_with_a_hash_is_quoted_in_the_compare_url() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(2), (sha(1),), "squashed (#7)")
    github.pull_commits[7] = [github.add(sha(500), (sha(1),), "wip")]
    resolve(github, sha(2), base_ref="fix#12")
    compare_urls = [url for url in github.calls if "/compare/" in url]
    assert compare_urls == [f"{ROOT}/compare/{sha(2)}...fix%2312"]


def test_a_null_compare_status_is_a_data_error_naming_the_path() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(2), (sha(1),), "squashed (#7)")
    github.compare[sha(2)] = None
    with pytest.raises(GitHubDataError) as info:
        resolve(github, sha(2))
    assert "/repos/acme/payments-core/compare/" in str(info.value)
    assert "status" in str(info.value)


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_a_commit_the_target_branch_contains_is_classified(status: str) -> None:
    github = FakeGitHub()
    github.add(sha(2), (sha(1),), "an older commit")
    github.add(sha(3), (sha(2), sha(900)), "Merge pull request #7")
    github.compare[sha(3)] = status
    assert resolve(github, sha(3)).kind == "merge"


def test_the_target_branch_check_compares_the_merge_commit_with_the_base_ref() -> None:
    github = FakeGitHub()
    github.add(sha(2), (sha(1),), "an older commit")
    github.add(sha(3), (sha(2), sha(900)), "Merge pull request #7")
    resolve(github, sha(3), base_ref="release/1.x")
    assert f"{ROOT}/compare/{sha(3)}...release/1.x" in github.calls


def test_messages_that_match_in_the_wrong_order_are_a_squash() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(10), (sha(1),), "second")
    github.add(sha(11), (sha(10),), "first")
    github.pull_commits[7] = [
        github.add(sha(500), (sha(1),), "first"),
        github.add(sha(501), (sha(500),), "second"),
    ]
    result = resolve(github, sha(11))
    assert (result.kind, result.base_commit) == ("squash", sha(10))


def test_only_some_matching_messages_is_a_squash() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(10), (sha(1),), "a different earliest message")
    github.add(sha(11), (sha(10),), "cap the retries")
    github.add(sha(12), (sha(11),), "document it")
    github.pull_commits[7] = [
        github.add(sha(500), (sha(1),), "add the retry"),
        github.add(sha(501), (sha(500),), "cap the retries"),
        github.add(sha(502), (sha(501),), "document it"),
    ]
    result = resolve(github, sha(12))
    assert (result.kind, result.base_commit) == ("squash", sha(11))


def test_a_history_shorter_than_the_pull_is_a_squash() -> None:
    github = FakeGitHub()
    github.add(sha(1), (), "cap the retries")
    github.add(sha(2), (sha(1),), "document it")
    github.pull_commits[7] = [
        github.add(sha(500), (), "add the retry"),
        github.add(sha(501), (sha(500),), "cap the retries"),
        github.add(sha(502), (sha(501),), "document it"),
    ]
    result = resolve(github, sha(2))
    assert (result.kind, result.base_commit) == ("squash", sha(1))


def test_a_pull_with_no_commits_is_a_squash() -> None:
    github = FakeGitHub()
    github.add(sha(1), (sha(0),), "base")
    github.add(sha(2), (sha(1),), "squashed (#7)")
    github.pull_commits[7] = []
    result = resolve(github, sha(2))
    assert (result.kind, result.base_commit, result.landed) == ("squash", sha(1), (sha(2),))


def test_a_matching_run_that_starts_at_a_root_commit_has_no_base_so_it_is_a_squash() -> None:
    # The earliest matching commit has no first parent, so there is no base to return as a
    # rebase: it falls back to the squash rule.
    github = FakeGitHub()
    github.add(sha(1), (), "add the retry")
    github.add(sha(2), (sha(1),), "cap the retries")
    github.pull_commits[7] = [
        github.add(sha(500), (), "add the retry"),
        github.add(sha(501), (sha(500),), "cap the retries"),
    ]
    result = resolve(github, sha(2))
    assert (result.kind, result.base_commit, result.landed) == ("squash", sha(1), (sha(2),))


def test_merge_base_requests_send_the_github_accept_header() -> None:
    github = FakeGitHub()
    landed, newest = rebased_pull(github, ["add the retry", "cap the retries"])
    resolve(github, newest)
    assert github.sent
    assert all(h.get("Accept") == "application/vnd.github+json" for h in github.sent)


def test_a_missing_merge_commit_is_the_transport_error_unchanged() -> None:
    github = FakeGitHub()
    with pytest.raises(HttpStatusError) as info:
        resolve(github, sha(404))
    assert info.value.status == 404


# --- get_commits ---


def test_get_commits_returns_the_pulls_commits_oldest_first_with_parents_and_aware_times() -> None:
    github = FakeGitHub()
    first = github.add(sha(500), (sha(1),), "add the retry")
    second = github.add(sha(501), (first, sha(2)), "cap the retries\n\nbody line")
    github.pull_commits[7] = [first, second]
    commits = make_source(github).get_commits(7)
    assert github.calls == [f"{ROOT}/pulls/7/commits?per_page=100"]
    assert github.sent[0].get("Accept") == "application/vnd.github+json"
    assert [commit.sha for commit in commits] == [first, second]
    assert commits[0].parents == (sha(1),)
    assert commits[1].parents == (first, sha(2))
    assert commits[1].message == "cap the retries\n\nbody line"
    assert commits[0].author_at == datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
    assert commits[0].committed_at == datetime(2026, 11, 18, 9, 5, tzinfo=UTC)


def test_get_commits_follows_the_link_header_to_the_next_page() -> None:
    github = FakeGitHub()
    first = github.add(sha(500), (sha(1),), "one")
    second = github.add(sha(501), (first,), "two")
    page_two = f"{ROOT}/pulls/7/commits?per_page=100&page=2"
    github.extra[f"{ROOT}/pulls/7/commits?per_page=100"] = Response(
        200,
        {"Link": f'<{page_two}>; rel="next"'},
        json.dumps([github.commit_json(first)]).encode(),
    )
    github.extra[page_two] = Response(200, {}, json.dumps([github.commit_json(second)]).encode())
    assert [c.sha for c in make_source(github).get_commits(7)] == [first, second]


def test_get_commits_rejects_a_commit_without_a_message_naming_the_path_only() -> None:
    github = FakeGitHub()
    broken = github.commit_json(github.add(sha(500), (sha(1),), "one"))
    del broken["commit"]["message"]
    github.extra[f"{ROOT}/pulls/7/commits?per_page=100"] = Response(
        200, {}, json.dumps([broken]).encode()
    )
    with pytest.raises(GitHubDataError) as info:
        make_source(github).get_commits(7)
    assert "/repos/acme/payments-core/pulls/7/commits" in str(info.value)
    assert "per_page" not in str(info.value)


# --- get_file ---


def file_response(content: bytes, **overrides: Any) -> Response:
    payload: dict[str, Any] = {
        "type": "file",
        "encoding": "base64",
        "content": base64.encodebytes(content).decode(),
    }
    payload.update(overrides)
    return Response(200, {}, json.dumps(payload).encode())


def test_get_file_decodes_the_base64_contents_to_raw_bytes() -> None:
    raw = bytes(range(256)) * 3  # not UTF-8, long enough for base64 line breaks
    github = FakeGitHub()
    url = f"{ROOT}/contents/src/a%20b.py?ref=feature%2Fx"
    github.extra[url] = file_response(raw)
    assert make_source(github).get_file("src/a b.py", "feature/x") == raw
    assert github.calls == [url]
    assert github.sent[0].get("Accept") == "application/vnd.github+json"


def test_get_file_of_a_directory_is_a_data_error_naming_the_path() -> None:
    github = FakeGitHub()
    github.extra[f"{ROOT}/contents/src?ref=abc"] = Response(200, {}, b"[]")
    with pytest.raises(GitHubDataError) as info:
        make_source(github).get_file("src", "abc")
    assert "/repos/acme/payments-core/contents/src" in str(info.value)
    assert "ref=" not in str(info.value)


@pytest.mark.parametrize("kind", ["symlink", "submodule", "dir"])
def test_get_file_of_something_that_is_not_a_file_is_a_data_error(kind: str) -> None:
    github = FakeGitHub()
    github.extra[f"{ROOT}/contents/link?ref=abc"] = file_response(b"target", type=kind)
    with pytest.raises(GitHubDataError) as info:
        make_source(github).get_file("link", "abc")
    assert "/repos/acme/payments-core/contents/link" in str(info.value)


def test_get_file_too_large_for_the_contents_api_is_a_data_error() -> None:
    github = FakeGitHub()
    github.extra[f"{ROOT}/contents/big.bin?ref=abc"] = file_response(b"", encoding="none")
    with pytest.raises(GitHubDataError) as info:
        make_source(github).get_file("big.bin", "abc")
    assert "/repos/acme/payments-core/contents/big.bin" in str(info.value)


def test_get_file_404_is_the_transport_error_unchanged() -> None:
    github = FakeGitHub()
    github.extra[f"{ROOT}/contents/gone.py?ref=abc"] = Response(404, {}, b"{}")
    with pytest.raises(HttpStatusError) as info:
        make_source(github).get_file("gone.py", "abc")
    assert info.value.status == 404


@pytest.mark.parametrize("content", ["!!!notb64", None, "QQ", "abcd!!!!", "café"])
def test_get_file_with_malformed_content_is_a_data_error(content: str | None) -> None:
    github = FakeGitHub()
    github.extra[f"{ROOT}/contents/x.py?ref=abc"] = Response(
        200, {}, json.dumps({"type": "file", "encoding": "base64", "content": content}).encode()
    )
    with pytest.raises(GitHubDataError) as info:
        make_source(github).get_file("x.py", "abc")
    assert "/repos/acme/payments-core/contents/x.py" in str(info.value)
    assert "ref=" not in str(info.value)


# --- clone_url ---


@pytest.mark.parametrize(
    ("host", "url"),
    [
        ("", "https://github.com/acme/payments-core.git"),
        ("github.com", "https://github.com/acme/payments-core.git"),
        ("github.example.com", "https://github.example.com/acme/payments-core.git"),
    ],
)
@pytest.mark.parametrize("token", [TOKEN, None])
def test_clone_url_has_no_credentials_with_or_without_auth(
    host: str, url: str, token: str | None
) -> None:
    github = FakeGitHub()
    source = make_source(github, host=host, token=token)
    assert source.clone_url() == url
    assert github.calls == []


def test_clone_url_strips_userinfo_from_the_host() -> None:
    source = make_source(FakeGitHub(), host="user:SECRET@github.example.com")
    assert source.clone_url() == "https://github.example.com/acme/payments-core.git"
    assert "SECRET" not in source.clone_url()
    assert "user:" not in source.clone_url()


@pytest.mark.parametrize(
    ("host", "root"),
    [
        ("user:SECRET@github.example.com", "https://github.example.com/api/v3"),
        ("user:SECRET@github.com", "https://api.github.com"),
    ],
)
def test_userinfo_in_the_host_never_reaches_the_api_origin(host: str, root: str) -> None:
    github = FakeGitHub()
    url = f"{root}/repos/acme/payments-core/pulls/7/commits?per_page=100"
    github.extra[url] = Response(200, {}, b"[]")

    assert make_source(github, host=host).get_commits(7) == []

    assert github.calls == [url]
