"""An in-memory ``SourceProvider`` for tests of code that talks to a git host.

The fake is seeded through its builder and records every provider call in its public
``calls`` log.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import cast

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider


class FakeSource(SourceProvider):
    """A provider whose answers are whatever its builder seeded.

    Stub: the builder stores its seeds, but no provider method serves them or writes
    the call log yet.
    """

    name = "fake"

    def __init__(
        self, page_size: int = 30, clone_url: str = "https://example.invalid/fake/repo.git"
    ) -> None:
        self.page_size = page_size
        self._clone_url = clone_url
        self._pulls: dict[int, PullRequest] = {}
        self._files: dict[int, list[PatchFile]] = {}
        self._commits: dict[int, list[Commit]] = {}
        self._merge_bases: dict[int, MergeBase | None] = {}
        self._blobs: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple[str, ...]] = []

    def add_pull(
        self,
        pull: PullRequest,
        *,
        files: Iterable[PatchFile] = (),
        commits: Iterable[Commit] = (),
        merge_base: MergeBase | None = None,
    ) -> FakeSource:
        """Seed a pull and what the provider returns for it."""
        self._pulls[pull.number] = pull
        self._files[pull.number] = list(files)
        self._commits[pull.number] = list(commits)
        self._merge_bases[pull.number] = merge_base
        return self

    def add_file(self, path: str, ref: str, content: bytes) -> FakeSource:
        """Seed the bytes ``get_file(path, ref)`` returns."""
        self._blobs[(path, ref)] = content
        return self

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        return iter(())

    def get_pull(self, number: int) -> PullRequest:
        return cast(PullRequest, None)

    def get_diff(self, number: int) -> list[PatchFile]:
        return []

    def get_commits(self, number: int) -> list[Commit]:
        return []

    def get_file(self, path: str, ref: str) -> bytes:
        return b""

    def clone_url(self) -> str:
        return ""

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        return cast(MergeBase, None)
