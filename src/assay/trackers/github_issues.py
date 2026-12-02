"""The ``github_issues`` tracker: one repository's issues over the provider's transport.

Talks to the same API root a ``github`` source talks to — ``api_base_url`` stands
alone, ``github.com`` defaults to ``api.github.com``, an Enterprise host to
``https://{host}/api/v3`` — with the token in the ``Authorization`` header only. The
linking step is the pure one every tracker shares; this adapter only fetches what a
key names: the issue, then its comments, paginated the way the provider paginates.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar
from urllib.parse import quote, urlsplit

from assay.sources.github import ACCEPT, _json, _need, _stamp, api_root
from assay.trackers.base import Candidate, Resolved, Ticket, TicketComment
from assay.trackers.linking import hints_before, link, link_keys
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

    def _root(self) -> str:
        return api_root(self._host, self._api_base)

    def probe(self) -> None:
        """Stub of the red commit: the repo probe request is the green commit's work."""
        return None

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        return link_keys(
            candidate, project_keys=self._project_keys, link_patterns=self._link_patterns
        )

    def resolve(self, candidate: Candidate) -> Resolved | None:
        """The ticket of the candidate's best key, with its comments before the pull's
        first commit as hints.

        A pull that links no key never reaches the host. An issue endpoint that answers
        with a pull request object is *no ticket* — ``None``, not an error. A read the
        host refuses — a bad credential (401), a forbidden one (403), a ticket that is
        gone (404) — is the transport's own error, carrying no token: the source aborts
        with nothing written instead of deciding the pull."""
        found = link(candidate, project_keys=self._project_keys, link_patterns=self._link_patterns)
        if not found.keys:
            return None
        key = found.keys[0]  # G17: one ticket per record; the first key is the ticket
        issue = self._issue(key)
        if issue is None:  # the issues endpoint answers for a pull request object too
            return None
        path = f"{self._root()}/repos/{self._repo}/issues/{quote(key, safe='')}"
        return Resolved(
            ticket=Ticket(
                key=key,
                title=_need(issue, "title", path),
                body="" if issue.get("body") is None else _need(issue, "body", path),
                state=_need(issue, "state", path),
                created_at=_stamp(_need(issue, "created_at", path), path, "created_at"),
            ),
            link_sources=(found.source,),
            hints=hints_before(self._comments(key), candidate.first_commit_at),
        )

    def _issue(self, key: str) -> dict[str, Any] | None:
        """The issue that key names, or None when the endpoint answers with a pull
        request object; a read the host refuses raises the transport error."""
        url = f"{self._root()}/repos/{self._repo}/issues/{quote(key, safe='')}"
        path = urlsplit(url).path
        response = self._client.request("GET", url, headers=ACCEPT)
        obj = _json(response, path, dict)
        if "pull_request" in obj:  # the issues endpoint also answers for pulls: not a ticket
            return None
        return obj

    def _comments(self, key: str) -> list[TicketComment]:
        """Every comment on the issue, in host order, page by page."""
        url = (
            f"{self._root()}/repos/{self._repo}/issues/{quote(key, safe='')}"
            f"/comments?per_page={self._page_size}"
        )
        path = urlsplit(url).path
        comments: list[TicketComment] = []
        for response in self._client.paginate(url, headers=ACCEPT):
            for entry in _json(response, path, list):
                author = _need(entry, "user", path)
                comments.append(
                    TicketComment(
                        id=str(_need(entry, "id", path)),
                        author=_need(author, "login", path),
                        created_at=_stamp(_need(entry, "created_at", path), path, "created_at"),
                        updated_at=_stamp(_need(entry, "updated_at", path), path, "updated_at"),
                        body="" if entry.get("body") is None else _need(entry, "body", path),
                    )
                )
        return comments


__all__ = ["GitHubIssues"]
