"""Source-provider adapter: the dataclasses and the ABC every git host implements (COLLECTOR 3).

Assay talks to git hosts only through :class:`SourceProvider`. A new host is a new
:class:`SourceProvider` subclass and changes nothing else in the pipeline.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal


@dataclass(frozen=True)
class Commit:
    """One commit of a pull."""

    sha: str
    parents: tuple[str, ...]
    author_at: datetime
    committed_at: datetime
    message: str


@dataclass(frozen=True)
class PatchFile:
    """One changed file of a pull."""

    path: str
    status: Literal["added", "modified", "removed", "renamed"]
    before_blob: str  # blob SHAs, used to fetch the real content when the text diff is not enough
    after_blob: str
    is_binary: bool
    diff: str | None  # unified diff; None for binary files
    previous_filename: str | None = None  # the file's name before a rename


@dataclass(frozen=True)
class PullRequest:
    """A pull request or merge request, as its host reports it."""

    number: int
    title: str
    body: str
    head_ref: str  # source branch
    base_ref: str  # target branch
    base_sha: str
    head_sha: str
    merge_commit_sha: str | None
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None  # None means not merged
    is_merged: bool  # explicit merged flag; never inferred from the state "closed"


@dataclass(frozen=True)
class MergeBase:
    """Where a pull landed: the tree its gold patch applies to."""

    base_commit: str  # first parent of the earliest commit the merge put on the target branch
    landed: tuple[str, ...]  # commits the merge put on the target branch
    base_sha_reported: str  # the base SHA as the provider reports it
    kind: Literal["merge", "squash", "rebase", "unknown"]


class SourceProvider(ABC):
    """A git host. Subclasses set :attr:`name` to the provider named in the config."""

    name: ClassVar[str]  # "github", "gitlab", "bitbucket_cloud", "bitbucket_dc", "git_http"

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        """Yield merged pulls with ``merged_at >= since`` in ascending (``merged_at``, ``number``)
        order, fetching pages as the consumer advances. ``since=None`` means no lower bound."""
        raise NotImplementedError

    def get_pull(self, number: int) -> PullRequest:
        """Return the pull with that number."""
        raise NotImplementedError

    def get_diff(self, number: int) -> list[PatchFile]:
        """Return the files a pull changed."""
        raise NotImplementedError

    def get_commits(self, number: int) -> list[Commit]:
        """Return a pull's commits, oldest first."""
        raise NotImplementedError

    def get_file(self, path: str, ref: str) -> bytes:
        """Return the bytes of one file at a commit."""
        raise NotImplementedError

    def clone_url(self) -> str:
        """Return a credential-free clone URL; credentials are injected at fetch time."""
        raise NotImplementedError

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        """Return the commit a pull's gold patch applies to and how the pull landed."""
        raise NotImplementedError


__all__ = ["Commit", "MergeBase", "PatchFile", "PullRequest", "SourceProvider"]
