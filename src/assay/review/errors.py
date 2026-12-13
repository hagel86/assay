"""The typed refusals of the sign-off queue (E8).

A refused verdict writes nothing: the store's transaction rolls back before any row
changes. These errors are the CLI's exit 2, never a traceback.
"""

from __future__ import annotations


class ReviewError(Exception):
    """Base class for the sign-off queue's refusals."""

    code = "review_error"


class NotPendingReview(ReviewError):
    """The item is missing, is a decision row, or has already been decided."""

    code = "not_pending_review"


class ApprovalRequirements(ReviewError):
    """An approve verdict does not carry what the item's severity requires.

    The bucket is unknown, the brief is empty, or a severity > 0 item was approved
    without both.
    """

    code = "approval_requirements"


class BriefGuardrail(ApprovalRequirements):
    """The requirements brief cannot be approved as it is: it is a placeholder, or shorter
    than ``review.min_brief_chars``.

    ``--force`` approves it anyway; the audit row then says that it was forced and what the
    guardrail would have refused.
    """

    code = "brief_guardrail"


class PruneNotAllowed(ReviewError):
    """The verdict prunes tests it may not prune, or prunes without saying why."""

    code = "prune_not_allowed"


class StatementDamaged(ReviewError):
    """The item's stored statement cannot be trusted, so it cannot be edited: its blob cannot be
    read, is no text, or carries no canary. A statement without the catalog's canary is a
    damaged record, not one to rewrite."""

    code = "statement_damaged"


__all__ = [
    "ApprovalRequirements",
    "BriefGuardrail",
    "NotPendingReview",
    "PruneNotAllowed",
    "ReviewError",
    "StatementDamaged",
]
