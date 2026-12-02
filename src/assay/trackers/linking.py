"""Linking a pull to ticket keys (COLLECTOR 4): closing references, then configured regexes.

Two steps, tried in order; the first that yields a key wins and says where it came
from. HTML comments are stripped before any reference is read, so a reference inside
a comment never links. Without ``project_keys``, several distinct regex keys are
:class:`LinkAmbiguous` rather than a guess; with ``project_keys``, only keys with a
listed project prefix count.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from assay.trackers.base import Candidate, TicketComment

CLOSING_SOURCE = "closing_reference"  # link_sources value of step 1
REGEX_SOURCE = "regex"  # link_sources value of step 2

CLOSING_KEYWORDS: tuple[str, ...] = (
    "close",
    "closes",
    "closed",
    "fix",
    "fixes",
    "fixed",
    "resolve",
    "resolves",
    "resolved",
)


class LinkAmbiguous(Exception):
    """The configured rules found several distinct ticket keys and cannot pick one."""


@dataclass(frozen=True)
class Link:
    """The keys a pull links to, best first, and the step that produced them."""

    keys: tuple[str, ...]
    source: str  # CLOSING_SOURCE or REGEX_SOURCE


def link(
    candidate: Candidate,
    *,
    project_keys: Sequence[str] = (),
    link_patterns: Sequence[str] = (),
) -> Link:
    """The keys ``candidate`` links to, best first, and the step that found them."""
    _ = candidate, project_keys, link_patterns
    return Link((), "")


def link_keys(
    candidate: Candidate,
    *,
    project_keys: Sequence[str] = (),
    link_patterns: Sequence[str] = (),
) -> tuple[str, ...]:
    """The keys ``candidate`` links to, best first; ``()`` when nothing links."""
    return link(candidate, project_keys=project_keys, link_patterns=link_patterns).keys


def hints_before(
    comments: Sequence[TicketComment], first_commit_at: datetime | None
) -> tuple[TicketComment, ...]:
    """The comments written strictly before ``first_commit_at``, in the order given.

    A comment at the boundary itself is not a hint. No first-commit time, no hints.
    """
    _ = comments, first_commit_at
    return ()


__all__ = [
    "CLOSING_KEYWORDS",
    "CLOSING_SOURCE",
    "Link",
    "LinkAmbiguous",
    "REGEX_SOURCE",
    "hints_before",
    "link",
    "link_keys",
]
