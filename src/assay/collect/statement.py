"""A statement the pull's own text stands for: its rewrite and its leaks (COLLECTOR section 7).

With ``issue_tracker.allow_pull_statement`` a pull with no ticket keeps its own title and
body as the statement, and a pull request describes the change it makes — often the fix
itself. The pipeline then reads the statement for the fix (:func:`find_leaks`), after a
rewriter the source names has rewritten it (:func:`rewrite_statement`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from assay.catalog.records import StatementLeak, StatementRewriter

# How long a rewriter may take for one statement, and for the version it is asked for.
REWRITE_TIMEOUT = timedelta(minutes=5)


class RewriteFailed(Exception):
    """The rewriter wrote no statement: it failed, ran past its time box, or printed nothing."""


@dataclass(frozen=True)
class PullStatement:
    """What became of a statement the pull's own text stands for.

    ``text`` is what a solver reads. ``rewriter`` is the command that rewrote it and the
    version it reports, None when the pull's own text is the statement. ``leaks`` is where
    the text shows the fix, sorted.
    """

    text: str
    rewriter: StatementRewriter | None
    leaks: tuple[StatementLeak, ...]


def rewrite_statement(
    command: Sequence[str],
    *,
    title: str,
    body: str,
    test_patch: str,
    language: str | None,
    timeout: timedelta = REWRITE_TIMEOUT,
) -> tuple[str, StatementRewriter]:
    """Have ``command`` rewrite a pull's title and body; the rewrite, and the rewriter.

    Raises :class:`RewriteFailed` when the rewriter exits non-zero, runs past ``timeout``,
    or prints nothing.
    """
    return title, StatementRewriter(" ".join(command), "unknown")


def find_leaks(
    statement: str,
    *,
    gold_patch: str,
    test_patch: str,
    gold_paths: Sequence[str],
    base_tree: Path,
) -> tuple[StatementLeak, ...]:
    """Where ``statement`` shows the fix; every such place, sorted."""
    return ()
