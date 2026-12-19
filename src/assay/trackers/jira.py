"""The ``jira`` tracker: Jira Cloud tickets over REST v3 (COLLECTOR 4, E11).

One Cloud site per tracker, named by its bare ``host`` (``example.atlassian.net``); the
API root is ``https://{host}/rest/api/3``. The credential is Basic — the two values the
config names as environment variables, joined with a colon and encoded, riding the
adapter's own ``Authorization`` header — because the client this tracker is built with
holds no token and so adds no Bearer one. ``probe`` is one ``GET /myself`` per source
per run; ``resolve`` reads the issue, then the issue's development panel, then its
comments page by page; ``link_keys`` is the pure step every tracker shares, with the
built-in Jira key pattern where no configured pattern stands.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar

from assay.trackers.base import Candidate, Resolved
from assay.trackers.linking import JIRA_KEY_PATTERN
from assay.transport.http import HttpClient


class JiraDataError(ValueError):
    """The site answered, but not with data assay can read: a body that is not JSON, a
    missing field, a value of the wrong shape."""


class JiraCloud:
    """Jira Cloud as an :class:`~assay.trackers.base.IssueTracker`."""

    name: ClassVar[str] = "jira"

    def __init__(
        self,
        repo: str,
        client: HttpClient,
        *,
        host: str,
        username: str | None = None,
        token: str | None = None,
        source_host: str = "",
        project_keys: Sequence[str] = (),
        link_patterns: Sequence[str] = (),
        page_size: int = 100,
    ) -> None:
        self._repo = repo
        self._client = client
        self._host = host
        self._username = username
        self._token = token
        self._source_host = source_host
        self._project_keys = tuple(project_keys)
        self._link_patterns = tuple(link_patterns) or (JIRA_KEY_PATTERN,)
        self._page_size = page_size

    def probe(self) -> None:
        """One ``GET /rest/api/3/myself`` per source per run: it proves the host is a
        Jira Cloud site speaking REST v3 and that the credential is accepted. A site
        that refuses raises the transport's own error — the source aborts with nothing
        written, before any candidate is linked."""
        raise NotImplementedError("JiraCloud.probe")

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        """The ticket keys the candidate links to, best first; no network."""
        raise NotImplementedError("JiraCloud.link_keys")

    def resolve(self, candidate: Candidate) -> Resolved | None:
        """The linked ticket with its hints, or ``None`` when no ticket resolves."""
        raise NotImplementedError("JiraCloud.resolve")

    def _headers(self) -> dict[str, str]:
        """The Accept header, and the Basic credential the two values build, when both
        are held. Neither value ever reaches a URL, an error or a log line."""
        raise NotImplementedError("JiraCloud._headers")

    def _issue(self, key: str) -> dict[str, Any] | None:
        """The issue that key names, or None when the site refuses it."""
        raise NotImplementedError("JiraCloud._issue")

    def _dev_links(self, issue_id: Any) -> tuple[Any, ...]:
        """The development panel's pull requests for the issue."""
        raise NotImplementedError("JiraCloud._dev_links")

    def _comments(self, key: str) -> list[Any]:
        """Every comment on the issue, in created order, page by page."""
        raise NotImplementedError("JiraCloud._comments")


__all__ = ["JiraCloud", "JiraDataError"]
