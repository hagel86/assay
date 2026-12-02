"""Issue-tracker adapters (COLLECTOR 4): the interface, the linking rules, ``github_issues``.

A new tracker is a new :class:`~assay.trackers.base.IssueTracker` implementation and an
entry in the registry (``assay.collect.registry``); the pipeline is unchanged.
"""

from assay.trackers.base import Candidate, IssueTracker, Resolved, Ticket, TicketComment
from assay.trackers.github_issues import GitHubIssues
from assay.trackers.linking import LinkAmbiguous, hints_before, link, link_keys

__all__ = [
    "Candidate",
    "GitHubIssues",
    "IssueTracker",
    "LinkAmbiguous",
    "Resolved",
    "Ticket",
    "TicketComment",
    "hints_before",
    "link",
    "link_keys",
]
