"""Source providers: the dataclasses and the contract every git host implements (COLLECTOR 3)."""

from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest, SourceProvider

__all__ = ["Commit", "MergeBase", "PatchFile", "PullRequest", "SourceProvider"]
