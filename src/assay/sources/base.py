"""Source-provider adapter: the dataclasses and the ABC every git host implements (COLLECTOR 3).

Assay talks to git hosts only through :class:`SourceProvider`. A new host is a new
:class:`SourceProvider` subclass and changes nothing else in the pipeline.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal, get_type_hints

from assay._validation import fail, require, require_aware, require_literal


@dataclass(frozen=True)
class Commit:
    """One commit of a pull."""

    sha: str
    parents: tuple[str, ...]
    author_at: datetime
    committed_at: datetime
    message: str

    def __post_init__(self) -> None:
        require_aware(self.author_at, "Commit.author_at")
        require_aware(self.committed_at, "Commit.committed_at")


@dataclass(frozen=True)
class PatchFile:
    """One changed file of a pull."""

    path: str
    status: Literal["added", "modified", "removed", "renamed", "changed"]
    before_blob: str  # blob SHAs, used to fetch the real content when the text diff is not enough
    after_blob: str
    is_binary: bool
    diff: str | None  # unified diff; None for binary files
    previous_filename: str | None = None  # the file's name before a rename

    def __post_init__(self) -> None:
        require_literal(self.status, get_type_hints(self.__class__)["status"], "PatchFile.status")
        if self.is_binary:
            require(self.diff is None, "PatchFile.diff", "be None for a binary file", self.diff)
        require(
            self.status != "renamed" or bool(self.previous_filename),
            "PatchFile.previous_filename",
            "be set for a renamed file",
            self.previous_filename,
        )
        require(
            self.status == "renamed" or self.previous_filename is None,
            "PatchFile.previous_filename",
            "be None unless the file was renamed",
            self.previous_filename,
        )
        require(
            self.status != "renamed" or self.previous_filename != self.path,
            "PatchFile.previous_filename",
            "differ from the path",
            self.previous_filename,
        )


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

    def __post_init__(self) -> None:
        require_aware(self.created_at, "PullRequest.created_at")
        require_aware(self.updated_at, "PullRequest.updated_at")
        if self.merged_at is not None:
            require_aware(self.merged_at, "PullRequest.merged_at")
        # The merge time and the merged flag imply each other: "closed" is not "merged".
        if self.is_merged:
            require(
                self.merged_at is not None,
                "PullRequest.merged_at",
                "be set when is_merged is true",
                self.merged_at,
            )
        elif self.merged_at is not None:
            fail("PullRequest.merged_at", "be None when is_merged is false", self.merged_at)


@dataclass(frozen=True)
class MergeBase:
    """Where a pull landed: the tree its gold patch applies to."""

    base_commit: str | None  # the commit whose tree the gold patch applies to; None if unknown
    landed: tuple[str, ...]  # commits the merge put on the target branch
    base_sha_reported: str  # the base SHA as the provider reports it
    kind: Literal["merge", "squash", "rebase", "unknown"]

    def __post_init__(self) -> None:
        require_literal(self.kind, get_type_hints(self.__class__)["kind"], "MergeBase.kind")
        if self.kind == "unknown":
            require(
                self.base_commit is None,
                "MergeBase.base_commit",
                "be None when kind is unknown",
                self.base_commit,
            )
        else:
            require(
                self.base_commit is not None,
                "MergeBase.base_commit",
                f"be set when kind is {self.kind}",
                self.base_commit,
            )


class SourceProvider(ABC):
    """A git host. Subclasses set :attr:`name` to the provider named in the config."""

    name: ClassVar[str]  # "github", "gitlab", "bitbucket_cloud", "bitbucket_dc", "git_http"

    @abstractmethod
    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        """Yield merged pulls with ``merged_at >= since`` in ascending (``merged_at``, ``number``)
        order, fetching pages as the consumer advances. ``since=None`` means no lower bound."""

    @abstractmethod
    def get_pull(self, number: int) -> PullRequest:
        """Return the pull with that number."""

    @abstractmethod
    def get_diff(self, number: int) -> list[PatchFile]:
        """Return the files a pull changed."""

    @abstractmethod
    def get_commits(self, number: int) -> list[Commit]:
        """Return a pull's commits, oldest first."""

    @abstractmethod
    def get_file(self, path: str, ref: str) -> bytes:
        """Return the bytes of one file at a commit."""

    @abstractmethod
    def clone_url(self) -> str:
        """Return a credential-free clone URL; credentials are injected at fetch time."""

    @abstractmethod
    def resolve_merge_base(self, pull: PullRequest) -> MergeBase:
        """Return the commit a pull's gold patch applies to and how the pull landed."""


__all__ = ["Commit", "MergeBase", "PatchFile", "PullRequest", "SourceProvider"]
