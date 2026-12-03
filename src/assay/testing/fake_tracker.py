"""An in-memory :class:`~assay.trackers.base.IssueTracker` for tests of code that links
and resolves tickets.

The fake is seeded through its builder and records every call in its public ``asked``,
``resolved`` and ``probes`` logs. Nothing touches a network; a ticket that was not
seeded does not resolve, the way a pull-request object in the issue endpoint's answer
does not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import ClassVar

from assay.trackers.base import Candidate, Resolved, Ticket, TicketComment
from assay.trackers.linking import LinkAmbiguous, hints_before


class FakeTracker:
    """A tracker whose links and tickets are whatever its builder seeded."""

    name: ClassVar[str] = "fake"

    def __init__(
        self,
        *,
        keys_by_number: Mapping[int, Sequence[str]] | None = None,
        ambiguous: Iterable[int] = (),
        tickets: Mapping[str, Ticket] | None = None,
        comments: Mapping[str, Sequence[TicketComment]] | None = None,
        errors: Mapping[int, BaseException] | None = None,
        probe_error: BaseException | None = None,
        link_sources: Sequence[str] = ("regex",),
    ) -> None:
        self._keys = {number: tuple(keys) for number, keys in (keys_by_number or {}).items()}
        self._ambiguous = tuple(ambiguous)
        self._tickets = dict(tickets or {})
        self._comments = {key: tuple(list) for key, list in (comments or {}).items()}
        self._errors = dict(errors or {})
        self._probe_error = probe_error
        self.link_sources = tuple(link_sources)
        self.asked: list[int] = []
        self.resolved: list[int] = []
        self.probes: int = 0

    def probe(self) -> None:
        """The seeded probe error, raised on every probe; a good probe only counts."""
        self.probes += 1
        if self._probe_error is not None:
            raise self._probe_error

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        """The seeded keys of the candidate's pull; the seeded ambiguous pulls raise."""
        self.asked.append(candidate.pull_number)
        if candidate.pull_number in self._ambiguous:
            raise LinkAmbiguous(f"pull {candidate.pull_number} links to several tickets")
        return self._keys.get(candidate.pull_number, ())

    def resolve(self, candidate: Candidate) -> Resolved | None:
        """The seeded ticket of the pull's first key, with the seeded comments as hints.

        A pull with no key, or whose key was not seeded, resolves to ``None``. A seeded
        error is raised instead of an answer."""
        self.resolved.append(candidate.pull_number)
        error = self._errors.get(candidate.pull_number)
        if error is not None:
            raise error
        keys = self._keys.get(candidate.pull_number, ())
        if not keys:
            return None
        ticket = self._tickets.get(keys[0])
        if ticket is None:
            return None
        return Resolved(
            ticket,
            self.link_sources,
            hints_before(self._comments.get(keys[0], ()), candidate.first_commit_at),
        )


__all__ = ["FakeTracker"]
