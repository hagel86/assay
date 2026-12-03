"""The gold side's binary files, fetched at the pull's head and stored as blobs (E5).

A binary file in the gold patch has no text diff to store. Its content is read from the
run's cache clone at the pull's head commit — the merge commit the change produced — never
from a second fetch over the network, and kept as a content-addressed blob beside the
diff, so a record's gold is reconstructible as text patch plus binary blobs.

The fetch refuses a pull, with the code the caller turns into a decision at the split
stage, when a gold binary cannot be held this way: a rename (no content entry of its own),
a symlink or a submodule (not binary blobs; the pull keeps the existing
``binary_gold_patch`` rejection), an added file the head tree does not actually contain
(``git_error``, the pull's own reproduction is broken), a diff path that could name
something outside the tree (``unsafe_binary_path``), an added empty file
(``no_patch_text``, C11's rule, visible here because the host marks empty adds binary), or
a file over the size caps (``gold_too_large``). A file the host calls removed is a deleted
entry without a blob. An LFS pointer is ordinary bytes at ``head_sha``: its pointer text is
what git stores, so it is what is fetched and kept — resolving it is out of scope.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from assay.sources.base import PatchFile

# A binary blob is capped per file and per record's gold side, hard-coded like every other
# size threshold (Q5); a pull over either cap skips as ``gold_too_large``, no record.
DEFAULT_BLOB_CAP = 5 * 1024 * 1024
DEFAULT_TOTAL_CAP = 20 * 1024 * 1024


@dataclass(frozen=True)
class Fetched:
    """One gold binary read from the head commit.

    ``mode`` is git's octal spelling, ``status`` the change the pull makes (``added``,
    ``modified``, ``deleted``) and ``data`` the bytes at ``head_sha:path`` — empty exactly
    when the file is deleted, for there is no head content to keep.
    """

    path: str
    mode: str
    status: Literal["added", "modified", "deleted"]
    data: bytes


@dataclass(frozen=True)
class Refused:
    """Why no entries could be fetched: the code the caller writes a decision under."""

    code: str


def _safe_path(path: str) -> bool:
    """Whether a diff path can only name something inside the tree it came from: relative,
    and with no ``..`` component. Git diff paths are relative, but they are validated."""
    if not path or path.startswith("/"):
        return False
    return ".." not in path.split("/")


def fetch_gold_binaries(
    repo: Path,
    head_sha: str,
    files: Sequence[PatchFile],
    *,
    blob_cap: int | None = None,
    total_cap: int | None = None,
) -> tuple[Fetched, ...] | Refused:
    """Read every gold binary of ``files`` from ``repo`` at ``head_sha``.

    ``repo`` is the run's cache clone, which holds the pull's merge commit; ``head_sha`` is
    that commit. ``blob_cap`` and ``total_cap`` default to the module's constants. Every
    file is read or refused whole: the first refusal answers for the pull, so no partial
    entry list comes back and no blob is written.
    """
    if not files:
        return ()  # nothing to fetch: the harmless answer, with no pull refused
    return Refused("binary_gold_patch")  # STUB: today's rejection, harmless


def materialize(tree: Path, fetched: Sequence[Fetched]) -> None:
    """Write ``fetched`` into a tree the text patches were applied to, so the patches plus
    the blobs rebuild the head tree: an added or modified file is written with its mode, a
    deleted one is removed."""
    return  # STUB
