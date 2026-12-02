"""An in-memory ``SourceProvider`` for tests of code that talks to a git host.

The fake is seeded through its builder and records every provider call in its public
``calls`` log.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider


class FakeSource(SourceProvider):
    """A provider whose answers are whatever its builder seeded.

    Asking for a pull, file or merge base that was not seeded raises :class:`KeyError`.
    ``list_merged_pulls`` fetches a page only once the consumer asks for its first pull,
    so ``calls`` shows how far the code under test has advanced through the listing.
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
        """Page through the seeded merged pulls, fetching each page only once it is reached."""
        self.calls.append(("list_merged_pulls", str(since)))
        pulls = [
            pull
            for pull in self._pulls.values()
            if pull.is_merged
            and pull.merged_at is not None
            and (since is None or pull.merged_at >= since)
        ]
        pulls.sort(key=lambda pull: (pull.merged_at, pull.number))
        for page_index, start in enumerate(range(0, len(pulls), self.page_size)):
            self.calls.append(("list_merged_pulls.page", str(page_index)))
            yield from pulls[start : start + self.page_size]

    def get_pull(self, number: int) -> PullRequest:
        self.calls.append(("get_pull", str(number)))
        return self._pulls[number]

    def get_diff(self, number: int) -> list[PatchFile]:
        self.calls.append(("get_diff", str(number)))
        return list(self._files[number])

    def get_commits(self, number: int) -> list[Commit]:
        self.calls.append(("get_commits", str(number)))
        return list(self._commits[number])

    def get_file(self, path: str, ref: str) -> bytes:
        self.calls.append(("get_file", path, ref))
        return self._blobs[(path, ref)]

    def clone_url(self) -> str:
        self.calls.append(("clone_url",))
        return self._clone_url

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        self.calls.append(("resolve_merge_base", str(pull.number)))
        merge_base = self._merge_bases[pull.number]
        if merge_base is None:
            raise KeyError(pull.number)
        return merge_base
