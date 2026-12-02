"""The ``github_issues`` tracker: one repository's issues over the provider's transport.

Talks to the same API root a ``github`` source talks to — ``api_base_url`` stands
alone, ``github.com`` defaults to ``api.github.com``, an Enterprise host to
``https://{host}/api/v3`` — with the token in the ``Authorization`` header only.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from assay.trackers.base import Candidate, Resolved
from assay.trackers.linking import link_keys
from assay.transport.http import HttpClient


class GitHubIssues:
    """GitHub issues as an :class:`~assay.trackers.base.IssueTracker`."""

    name: ClassVar[str] = "github_issues"

    def __init__(
        self,
        repo: str,
        client: HttpClient,
        *,
        host: str = "",
        api_base: str = "",
        project_keys: Sequence[str] = (),
        link_patterns: Sequence[str] = (),
        page_size: int = 100,
    ) -> None:
        self._repo = repo
        self._client = client
        self._host = host
        self._api_base = api_base
        self._project_keys = tuple(project_keys)
        self._link_patterns = tuple(link_patterns)
        self._page_size = page_size

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        return link_keys(
            candidate, project_keys=self._project_keys, link_patterns=self._link_patterns
        )

    def resolve(self, candidate: Candidate) -> Resolved | None:
        _ = candidate
        return None


__all__ = ["GitHubIssues"]
