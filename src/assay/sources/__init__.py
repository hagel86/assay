"""Source providers: the dataclasses and the contract every git host implements (COLLECTOR 3)."""

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider
from assay.sources.github import GitHubDataError, GitHubSource

__all__ = [
    "Commit",
    "GitHubDataError",
    "GitHubSource",
    "MergeBase",
    "PatchFile",
    "PullRequest",
    "SourceProvider",
]
