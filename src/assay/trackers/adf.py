"""Atlassian Document Format (ADF) to plain text (COLLECTOR 4, E11).

A Jira Cloud ticket's ``description`` and its comments' bodies are ADF documents, not
text. This module reads one into the plain text a problem statement is built from: a
total function over any JSON value — a host that answers with something else than a
document gets empty text, a document nested deeper than the reader walks gets the typed
refusal, and no input can raise anything else.
"""

from __future__ import annotations

from typing import Any


class AdfDataError(ValueError):
    """The document nests deeper than the reader walks, so no stack can overflow on it."""


def adf_to_text(value: Any) -> str:
    """The plain text of an ADF document: paragraphs blank-line separated, lists as
    bullets and numbers, code fenced, tables one line a row."""
    raise NotImplementedError("adf_to_text")


__all__ = ["AdfDataError", "adf_to_text"]
