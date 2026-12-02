"""GitHub adapter: the GitHub REST API as a SourceProvider (COLLECTOR 3)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import ClassVar

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider
from assay.transport.http import HttpClient


class GitHubDataError(ValueError):
    """The host answered, but not with data assay can read: a missing field, an unknown
    value, a body that is not the thing that was asked for."""


class GitHubSource(SourceProvider):
    name: ClassVar[str] = "github"

    def __init__(
        self, repo: str, client: HttpClient, *, host: str = "", page_size: int = 100
    ) -> None:
        self._repo = repo
        self._client = client
        self._host = host
        self._page_size = page_size

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        return iter(())

    def get_pull(self, number: int) -> PullRequest:
        raise GitHubDataError("stub")

    def get_diff(self, number: int) -> list[PatchFile]:
        return []

    def get_commits(self, number: int) -> list[Commit]:
        raise NotImplementedError("C4")

    def get_file(self, path: str, ref: str) -> bytes:
        raise NotImplementedError("C4")

    def clone_url(self) -> str:
        raise NotImplementedError("C4")

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        raise NotImplementedError("C4")
