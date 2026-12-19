"""The issue-tracker interface (COLLECTOR 4): one ticket resolved for one candidate.

A tracker is asked about a *candidate* — the pull side of a link, everything the
collector already carries when it reaches the ticket criterion — and answers with the
ticket it links to and the hints its comments carry, or ``None`` when no ticket
resolves. The linking rules themselves (closing references, configured regexes) are
pure and live in :mod:`assay.trackers.linking`; a tracker that cannot reach its host
raises the transport errors rather than inventing a ticket.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Protocol

from assay._validation import require_aware, require_str


@dataclass(frozen=True)
class Candidate:
    """The pull side of a link: what the collector carries when it asks a tracker.

    ``first_commit_at`` is the earliest author time among the pull's commits; a tracker
    needs it to cut the hints. ``commit_messages`` carries the pull's commit messages in
    order — closing references live there too, not only in the title and body.
    """

    repo: str  # "owner/name", as the source configures it
    pull_number: int
    title: str
    body: str
    commit_messages: tuple[str, ...] = ()
    first_commit_at: datetime | None = None

    def __post_init__(self) -> None:
        require_str(self.repo, "Candidate.repo")
        if self.first_commit_at is not None:
            require_aware(self.first_commit_at, "Candidate.first_commit_at")


@dataclass(frozen=True)
class TicketComment:
    """One comment on a ticket (COLLECTOR 4). Timestamps are aware."""

    id: str
    author: str
    created_at: datetime
    updated_at: datetime
    body: str

    def __post_init__(self) -> None:
        require_aware(self.created_at, "TicketComment.created_at")
        require_aware(self.updated_at, "TicketComment.updated_at")


@dataclass(frozen=True)
class DevLink:
    """One entry of a tracker's development panel (COLLECTOR 4): a commit, a pull or a
    build the ticket's panel links to."""

    kind: str  # "commit", "pull" or "build"
    sha: str | None
    pull_number: int | None
    url: str


@dataclass(frozen=True)
class Ticket:
    """One ticket (COLLECTOR 4): the text a problem statement is built from."""

    key: str  # tracker-native id: "4821", "PAY-123"
    title: str
    body: str
    state: str
    created_at: datetime
    project: str | None = None  # the Jira project key, the GitLab project, the team
    dev_links: tuple[DevLink, ...] = ()  # the development panel's entries, as read

    def __post_init__(self) -> None:
        require_str(self.key, "Ticket.key")
        require_aware(self.created_at, "Ticket.created_at")


@dataclass(frozen=True)
class Resolved:
    """The ticket a candidate links to, and the hints its comments carry."""

    ticket: Ticket
    link_sources: tuple[str, ...]  # ("dev_panel",), ("closing_reference",) or ("regex",)
    hints: tuple[TicketComment, ...]  # the comments written strictly before first_commit_at


class IssueTracker(Protocol):
    """What a tracker serves: the link step for the gate, the resolution for the record.

    ``probe`` is the one repo read a run opens with, before its first candidate links.
    ``link_keys`` is pure and never touches the host — the metadata gate asks it before
    any diff is fetched. ``resolve`` fetches the ticket and its comments and may raise
    the transport errors; only a pull-request object in the issue endpoint's answer —
    or, past a good probe, a 404 — comes back as ``None``.
    """

    name: ClassVar[str]

    def probe(self) -> None:
        """The one repo/project probe a run makes, before its first candidate links.

        A read on the tracker's own repo endpoint — for GitHub, ``GET /repos/{owner}/
        {repo}`` on the tracker's api root, with the tracker's credential. A read the
        host refuses — a bad credential (401), a forbidden one (403), a repo that is
        gone (404) — raises: the source aborts with nothing written, the way a refused
        ticket read does, before any candidate is linked."""
        ...

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        """The ticket keys the candidate links to, best first; no network.

        Raises :class:`~assay.trackers.linking.LinkAmbiguous` when the configured rules
        find several distinct keys and cannot pick one."""
        ...

    def resolve(self, candidate: Candidate) -> Resolved | None:
        """The linked ticket with its hints, or ``None`` when no ticket resolves.

        ``None`` covers a link that resolved to a pull request object rather than an
        issue, and — the repo probe having vouched for the repo — a ticket that is gone
        (404). A read the host refuses otherwise — a bad credential (401), a forbidden
        one (403) — raises: the source aborts with nothing written, the way a transient
        failure does, instead of deciding the pull."""
        ...


__all__ = ["Candidate", "DevLink", "IssueTracker", "Resolved", "Ticket", "TicketComment"]
