"""GitHub adapter: the GitHub REST API as a SourceProvider (COLLECTOR 3)."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any, ClassVar, TypeVar
from urllib.parse import quote, urlsplit

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider
from assay.transport.http import HttpClient, Response

ACCEPT = {"Accept": "application/vnd.github+json"}
FILE_STATUSES = frozenset({"added", "modified", "removed", "renamed", "changed"})

T = TypeVar("T", dict[Any, Any], list[Any])


def bare_host(host: str) -> str:
    """The configured host without any userinfo: credentials never go into a URL."""
    return (host or "github.com").rpartition("@")[2]


def api_root(host: str, api_base: str) -> str:
    """The API root a github source or tracker talks to (COLLECTOR 3): a configured
    ``api_base`` stands alone; otherwise ``https://api.github.com`` for github.com and
    ``https://{host}/api/v3`` for an Enterprise host. The token is never part of it —
    it rides the client's ``Authorization`` header."""
    if api_base:
        return api_base
    bare = bare_host(host)
    return "https://api.github.com" if bare == "github.com" else f"https://{bare}/api/v3"


class GitHubDataError(ValueError):
    """The host answered, but not with data assay can read: a missing field, an unknown
    value, a body that is not the thing that was asked for."""


def _json(response: Response, path: str, kind: type[T]) -> T:
    """The body as JSON of ``kind``; anything else is a GitHubDataError naming the endpoint."""
    try:
        value = json.loads(response.body)
    except ValueError as error:
        raise GitHubDataError(f"{path}: the body is not valid JSON ({error})") from None
    if not isinstance(value, kind):
        raise GitHubDataError(
            f"{path}: the body is a JSON {type(value).__name__}, not a {kind.__name__}"
        )
    return value


def _need(obj: dict[str, Any], key: str, path: str) -> Any:
    if key not in obj:
        raise GitHubDataError(f"{path}: the object has no {key} field")
    return obj[key]


def _stamp(value: Any, path: str, key: str) -> datetime:
    """An ISO timestamp with a trailing ``Z`` read as aware UTC."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise GitHubDataError(f"{path}: {key} is {value!r}, not a timestamp") from None


def _pull(obj: dict[str, Any], path: str, number: int) -> PullRequest:
    """One GitHub pull object as a PullRequest; ``merged_at`` must be present (null allowed)."""
    if "merged_at" not in obj:
        raise GitHubDataError(f"{path}: pull {number} has no merged_at field")
    merged_at = obj["merged_at"]
    base = _need(obj, "base", path)
    head = _need(obj, "head", path)
    # A missing merge_commit_sha key is None on purpose: C4 reads None as kind=unknown.
    return PullRequest(
        number=number,
        title=_need(obj, "title", path),
        body="" if obj.get("body") is None else obj["body"],
        base_ref=_need(base, "ref", path),
        base_sha=_need(base, "sha", path),
        head_ref=_need(head, "ref", path),
        head_sha=_need(head, "sha", path),
        merge_commit_sha=obj.get("merge_commit_sha"),
        created_at=_stamp(_need(obj, "created_at", path), path, "created_at"),
        updated_at=_stamp(_need(obj, "updated_at", path), path, "updated_at"),
        merged_at=None if merged_at is None else _stamp(merged_at, path, "merged_at"),
        is_merged=merged_at is not None,
    )


def _commit(obj: dict[str, Any], path: str) -> Commit:
    """One GitHub commit object as a Commit; a missing field anywhere is a GitHubDataError."""
    inner = _need(obj, "commit", path)
    parents = _need(obj, "parents", path)
    return Commit(
        sha=_need(obj, "sha", path),
        parents=tuple(_need(parent, "sha", path) for parent in parents),
        author_at=_stamp(_need(_need(inner, "author", path), "date", path), path, "author.date"),
        committed_at=_stamp(
            _need(_need(inner, "committer", path), "date", path), path, "committer.date"
        ),
        message=_need(inner, "message", path),
    )


class GitHubSource(SourceProvider):
    name: ClassVar[str] = "github"

    def __init__(
        self,
        repo: str,
        client: HttpClient,
        *,
        host: str = "",
        page_size: int = 100,
        api_base: str = "",
    ) -> None:
        self._repo = repo
        self._client = client
        self._host = host
        self._page_size = page_size
        self._api_base = api_base

    def _bare_host(self) -> str:
        """The configured host without any userinfo: credentials never go into a URL."""
        return bare_host(self._host)

    def _root(self) -> str:
        """The API root: a configured ``api_base`` stands alone; otherwise
        ``https://api.github.com`` for github.com and ``https://{host}/api/v3`` for an
        Enterprise host. The token is never part of it — the client carries it in the
        ``Authorization`` header."""
        return api_root(self._host, self._api_base)

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        url = (
            f"{self._root()}/repos/{self._repo}/pulls"
            f"?state=closed&sort=updated&direction=desc&per_page={self._page_size}"
        )
        path = urlsplit(url).path
        pulls: list[PullRequest] = []
        for response in self._client.paginate(url, headers=ACCEPT):
            entries = _json(response, path, list)
            for entry in entries:
                pull = _pull(entry, path, _need(entry, "number", path))
                if pull.merged_at is not None and (since is None or pull.merged_at >= since):
                    pulls.append(pull)
            # Sorted by updated_at descending, so once the last entry predates ``since``
            # nothing on a later page can be merged at or after it.
            if since is not None and entries:
                updated = _stamp(_need(entries[-1], "updated_at", path), path, "updated_at")
                if updated < since:
                    break
        pulls.sort(key=lambda pull: (pull.merged_at, pull.number))
        yield from pulls

    def get_pull(self, number: int) -> PullRequest:
        url = f"{self._root()}/repos/{self._repo}/pulls/{number}"
        path = urlsplit(url).path
        response = self._client.request("GET", url, headers=ACCEPT)
        return _pull(_json(response, path, dict), path, number)

    def get_diff(self, number: int) -> list[PatchFile]:
        url = f"{self._root()}/repos/{self._repo}/pulls/{number}/files?per_page=100"
        path = urlsplit(url).path
        files: list[PatchFile] = []
        for response in self._client.paginate(url, headers=ACCEPT):
            for entry in _json(response, path, list):
                status = entry.get("status")
                if status not in FILE_STATUSES:
                    raise GitHubDataError(
                        f"{path}: file status {status!r} is not one of "
                        "added, modified, removed, renamed, changed"
                    )
                filename = _need(entry, "filename", path)
                previous = entry.get("previous_filename") if status == "renamed" else None
                if status == "renamed" and not previous:
                    raise GitHubDataError(
                        f"{path}: renamed file {filename!r} has no previous_filename"
                    )
                if status == "renamed" and previous == filename:
                    raise GitHubDataError(
                        f"{path}: renamed file {filename!r} is renamed to its own name"
                    )
                files.append(
                    PatchFile(
                        path=filename,
                        status=status,
                        before_blob="",
                        after_blob=_need(entry, "sha", path),
                        is_binary="patch" not in entry,
                        diff=entry.get("patch"),
                        previous_filename=previous,
                    )
                )
        return files

    def _commit_at(self, commit_sha: str) -> Commit:
        """The commit with that sha; HTTP errors propagate unchanged."""
        url = f"{self._root()}/repos/{self._repo}/commits/{commit_sha}"
        path = urlsplit(url).path
        return _commit(_json(self._client.request("GET", url, headers=ACCEPT), path, dict), path)

    def _branch_status(self, commit_sha: str, base_ref: str) -> str:
        """The compare status of ``commit_sha`` against the target branch."""
        url = (
            f"{self._root()}/repos/{self._repo}/compare/{commit_sha}...{quote(base_ref, safe='/')}"
        )
        path = urlsplit(url).path
        status = _need(
            _json(self._client.request("GET", url, headers=ACCEPT), path, dict), "status", path
        )
        if not isinstance(status, str):
            raise GitHubDataError(f"{path}: status is {status!r}, not a string")
        return status

    def get_commits(self, number: int) -> list[Commit]:
        url = f"{self._root()}/repos/{self._repo}/pulls/{number}/commits?per_page=100"
        path = urlsplit(url).path
        return [
            _commit(entry, path)
            for response in self._client.paginate(url, headers=ACCEPT)
            for entry in _json(response, path, list)
        ]

    def get_file(self, path: str, ref: str) -> bytes:
        url = (
            f"{self._root()}/repos/{self._repo}/contents/{quote(path, safe='/')}"
            f"?ref={quote(ref, safe='')}"
        )
        endpoint = urlsplit(url).path
        obj = _json(self._client.request("GET", url, headers=ACCEPT), endpoint, dict)
        if _need(obj, "type", endpoint) != "file" or _need(obj, "encoding", endpoint) != "base64":
            raise GitHubDataError(
                f"{endpoint}: the body is a {obj.get('type')!r} with encoding "
                f"{obj.get('encoding')!r}, not a base64-encoded file"
            )
        content = _need(obj, "content", endpoint)
        if not isinstance(content, str):
            raise GitHubDataError(f"{endpoint}: content is {content!r}, not a string")
        try:
            return base64.b64decode("".join(content.split()), validate=True)
        except ValueError as error:  # binascii.Error, and non-ASCII text, are ValueErrors
            raise GitHubDataError(f"{endpoint}: content is not valid base64 ({error})") from None

    def clone_url(self) -> str:
        return f"https://{self._bare_host()}/{self._repo}.git"

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        # pull.base_sha is what the host reported, never the commit the gold patch applies to.
        unknown = MergeBase(None, (), pull.base_sha, "unknown")
        if pull.merge_commit_sha is None:
            return unknown
        sha = pull.merge_commit_sha
        merge = self._commit_at(sha)
        if len(merge.parents) not in (1, 2):  # root commit or octopus merge
            return unknown
        if self._branch_status(sha, pull.base_ref) not in ("ahead", "identical"):
            return unknown
        if len(merge.parents) == 2:
            return MergeBase(merge.parents[0], (sha,), pull.base_sha, "merge")
        # One parent: squash and rebase both land a single first-parent chain. A rebase's
        # landed commits carry the pull's own messages in the same order; compare the chain
        # against the pull's commits, newest against newest.
        landed = self.get_commits(pull.number)
        count = len(landed)
        chain = [merge]
        while len(chain) < count and chain[-1].parents:
            if chain[-1].message != landed[count - len(chain)].message:
                break
            chain.append(self._commit_at(chain[-1].parents[0]))
        if len(chain) == count and chain[count - 1].message == landed[0].message:
            earliest = chain[count - 1]
            if earliest.parents:
                return MergeBase(
                    earliest.parents[0],
                    tuple(commit.sha for commit in reversed(chain)),
                    pull.base_sha,
                    "rebase",
                )
        return MergeBase(merge.parents[0], (sha,), pull.base_sha, "squash")
