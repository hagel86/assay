"""GitHub adapter: the GitHub REST API as a SourceProvider (COLLECTOR 3)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any, ClassVar, TypeVar
from urllib.parse import urlsplit

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider
from assay.transport.http import HttpClient, Response

ACCEPT = {"Accept": "application/vnd.github+json"}
FILE_STATUSES = frozenset({"added", "modified", "removed", "renamed"})

T = TypeVar("T", dict[Any, Any], list[Any])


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


class GitHubSource(SourceProvider):
    name: ClassVar[str] = "github"

    def __init__(
        self, repo: str, client: HttpClient, *, host: str = "", page_size: int = 100
    ) -> None:
        self._repo = repo
        self._client = client
        self._host = host
        self._page_size = page_size

    def _root(self) -> str:
        if self._host in ("", "github.com"):
            return "https://api.github.com"
        return f"https://{self._host}/api/v3"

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
                        "added, modified, removed, renamed"
                    )
                files.append(
                    PatchFile(
                        path=_need(entry, "filename", path),
                        status=status,
                        before_blob="",
                        after_blob=_need(entry, "sha", path),
                        is_binary="patch" not in entry,
                        diff=entry.get("patch"),
                        previous_filename=entry.get("previous_filename")
                        if status == "renamed"
                        else None,
                    )
                )
        return files

    def get_commits(self, number: int) -> list[Commit]:
        raise NotImplementedError("C4")

    def get_file(self, path: str, ref: str) -> bytes:
        raise NotImplementedError("C4")

    def clone_url(self) -> str:
        raise NotImplementedError("C4")

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        raise NotImplementedError("C4")
