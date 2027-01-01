"""Linking a pull to ticket keys (COLLECTOR 4): closing references, then configured regexes.

Two steps, tried in order; the first that yields a key wins and says where it came
from, and only that step's key is used — ``link_sources`` records the step that
produced it, never the one that lost. HTML comments are stripped before any reference
is read, so a reference inside a comment never links, and an unclosed comment hides
the rest of its text. Without ``project_keys``, several distinct regex keys are
:class:`LinkAmbiguous` rather than a guess; with ``project_keys``, only keys with a
listed project prefix count, and several keys that count are still ambiguous — the
project filter decides *which* keys count, not which of them wins. Several closing
references are not ambiguous: the first in scan order wins deterministically, one
ticket per record (G17). Step 1 is GitHub's spelling of a ticket, and names none of
jira's: that tracker takes ``link(..., closing_references=False)`` and links by its
patterns alone.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from assay.collect.record import strip_html_comments
from assay.trackers.base import Candidate, DevLink, TicketComment

CLOSING_SOURCE = "closing_reference"  # link_sources value of step 1
REGEX_SOURCE = "regex"  # link_sources value of step 2
DEV_PANEL_SOURCE = "dev_panel"  # link_sources value of a ticket's development panel

# The key pattern a jira tracker links by when neither the tracker nor the source
# configures one: a Jira project key, upper case letters and digits, a dash, a number.
JIRA_KEY_PATTERN = r"\b([A-Z][A-Z0-9]+-\d+)\b"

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

# Longest first, so `closes` is tried before its `close` prefix could win the alternation.
_KEYWORDS = "|".join(
    re.escape(keyword) for keyword in sorted(CLOSING_KEYWORDS, key=len, reverse=True)
)
# A closing reference is `<keyword> #N` in the same repository, or
# `<keyword> owner/repo#N` for another repository's ticket — GitHub requires the
# keyword in both forms, and a keyword may carry a colon (`Fixes: #7`). The number
# ends at the reference's end (`#5abc` is no reference to 5). A bare `#N`, keyword or
# no, links nothing.
_CLOSING_REFERENCE = re.compile(
    rf"\b(?:{_KEYWORDS}):?\s+(?:#(?P<number>\d+)\b|(?P<where>[^\s#]+/[^\s#]+)#(?P<cross>\d+)\b)",
    re.IGNORECASE,
)


class LinkAmbiguous(Exception):
    """The configured rules found several distinct ticket keys and cannot pick one."""


@dataclass(frozen=True)
class Link:
    """The keys a pull links to, best first, and the step that produced them."""

    keys: tuple[str, ...]
    source: str  # CLOSING_SOURCE or REGEX_SOURCE


def _texts(candidate: Candidate) -> list[str]:
    """The texts a reference may hide in — title, body, commit messages — comment-free."""
    return [
        strip_html_comments(text)
        for text in (candidate.title, candidate.body, *candidate.commit_messages)
    ]


def _same_repo(where: str, repo: str) -> bool:
    """Whether a cross-reference names the candidate's own repository — compared the
    identity way, without case: GitHub's own names differ in case freely."""
    return where.strip().lower() == repo.strip().lower()


def _closing_keys(candidate: Candidate) -> tuple[str, ...]:
    """Every repository's closing references, first found first, duplicates dropped.
    The number is the host's spelling of the ticket: leading zeroes are dropped, so
    `#005` and `#5` name one ticket."""
    keys: list[str] = []
    for text in _texts(candidate):
        for match in _CLOSING_REFERENCE.finditer(text):
            number = match.group("number")
            if number is not None:
                key = number.lstrip("0") or "0"
            else:
                where = match.group("where") or ""
                if not _same_repo(where, candidate.repo):  # another repository's ticket
                    continue
                cross = match.group("cross") or ""
                key = cross.lstrip("0") or "0" if cross else ""
            if key and key not in keys:
                keys.append(key)
    return tuple(keys)


def _regex_keys(candidate: Candidate, patterns: Sequence[str]) -> tuple[str, ...]:
    """The keys the configured patterns find, first found first, duplicates dropped.

    A pattern with a capture group yields the group — the key inside its surroundings;
    one without yields the whole match."""
    keys: list[str] = []
    texts = _texts(candidate)
    for pattern in patterns:
        compiled = re.compile(pattern)
        for text in texts:
            for match in compiled.finditer(text):
                key = match.group(1) if compiled.groups else match.group(0)
                if key and key not in keys:
                    keys.append(key)
    return tuple(keys)


def _in_project(key: str, prefix: str) -> bool:
    """Whether ``key`` belongs to the project ``prefix`` names: the prefix is a project,
    not any string that happens to start with it — PAY admits ``PAY-9``, never
    ``PAYROLL-9``. A prefix that already ends in the separator matches by it as it
    always did."""
    if prefix.endswith("-"):
        return key.startswith(prefix)
    return key == prefix or key.startswith(f"{prefix}-")


def link(
    candidate: Candidate,
    *,
    project_keys: Sequence[str] = (),
    link_patterns: Sequence[str] = (),
    closing_references: bool = True,
) -> Link:
    """The keys ``candidate`` links to, best first, and the step that found them.

    Step 1 is left out when ``closing_references`` is false: a tracker whose tickets
    the reference's number does not name — jira, which reads a bare number at its
    issue endpoint as an issue's id — links by its patterns alone.

    Raises :class:`LinkAmbiguous` when the regex step counts several distinct keys —
    the keys left after ``project_keys`` kept only the ones of a listed project."""
    closing = _closing_keys(candidate) if closing_references else ()
    if closing:  # step 1 wins; the regexes are not consulted at all. G17: one ticket per
        # record, so several closing references pick the first in scan order, and the
        # rest are dropped rather than aggregated.
        return Link(closing[:1], CLOSING_SOURCE)
    keys = _regex_keys(candidate, link_patterns)
    counted = [
        key for key in keys if not project_keys or any(_in_project(key, p) for p in project_keys)
    ]
    if len(counted) > 1:
        raise LinkAmbiguous("several ticket keys match: " + ", ".join(counted))
    return Link(tuple(counted), REGEX_SOURCE)


def link_keys(
    candidate: Candidate,
    *,
    project_keys: Sequence[str] = (),
    link_patterns: Sequence[str] = (),
    closing_references: bool = True,
) -> tuple[str, ...]:
    """The keys ``candidate`` links to, best first; ``()`` when nothing links."""
    return link(
        candidate,
        project_keys=project_keys,
        link_patterns=link_patterns,
        closing_references=closing_references,
    ).keys


def hints_before(
    comments: Sequence[TicketComment], first_commit_at: datetime | None
) -> tuple[TicketComment, ...]:
    """The comments written strictly before ``first_commit_at``, in the order given.

    A comment counts at the later of its created and updated times: the body carried
    is the comment's current text, so an edit after the first commit is post-commit
    text whatever the comment said when it was written. A comment at the boundary
    itself is not a hint — a solution spoken one second after the first commit is as
    much a leak as one an hour after. No first-commit time, no hints. Aware datetimes
    only; a comment's time is never compared with a naive one.
    """
    if first_commit_at is None:
        return ()
    return tuple(
        comment
        for comment in comments
        if max(comment.created_at, comment.updated_at) < first_commit_at
    )


def dev_panel_link(links: Sequence[DevLink], *, repo: str, number: int) -> bool:
    """Whether the ticket's development panel holds the candidate's pull: an entry
    whose pull number is the candidate's and whose URL path is ``/{owner}/{repo}/
    pull/{number}`` for the candidate's repository, compared without case."""
    for entry in links:
        if entry.pull_number != number:
            continue
        parts = [part for part in urlsplit(entry.url).path.split("/") if part]
        if len(parts) != 4 or parts[2] != "pull" or parts[3] != str(number):
            continue
        if f"{parts[0]}/{parts[1]}".lower() == repo.strip().lower():
            return True
    return False


__all__ = [
    "CLOSING_KEYWORDS",
    "CLOSING_SOURCE",
    "DEV_PANEL_SOURCE",
    "JIRA_KEY_PATTERN",
    "Link",
    "LinkAmbiguous",
    "REGEX_SOURCE",
    "dev_panel_link",
    "hints_before",
    "link",
    "link_keys",
]
