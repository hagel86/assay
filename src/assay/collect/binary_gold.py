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
from typing import Final, Literal

from assay import git
from assay.sources.base import PatchFile

# A binary blob is capped per file and per record's gold side, hard-coded like every other
# size threshold (Q5); a pull over either cap skips as ``gold_too_large``, no record.
DEFAULT_BLOB_CAP = 5 * 1024 * 1024
DEFAULT_TOTAL_CAP = 20 * 1024 * 1024

# The host's change status and the entry status it becomes: a removed file is deleted at
# the head commit, and a renamed one becomes no entry at all.
_STATUS: Final[dict[str, Literal["added", "modified", "deleted"]]] = {
    "added": "added",
    "modified": "modified",
    "removed": "deleted",
}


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
    blob_limit = DEFAULT_BLOB_CAP if blob_cap is None else blob_cap
    total_limit = DEFAULT_TOTAL_CAP if total_cap is None else total_cap
    fetched: list[Fetched] = []
    total = 0
    for file in files:
        status = _STATUS.get(file.status)
        if status is None:  # a rename is no content entry of its own: nothing to keep
            return Refused("no_patch_text")
        if status == "deleted":  # gone at the head commit: an entry without a blob
            fetched.append(Fetched(file.path, "", "deleted", b""))
            continue
        if not _safe_path(file.path):
            return Refused("unsafe_binary_path")
        entry = git.entry_at(repo, head_sha, file.path)
        if entry is None:  # the head tree lacks a file the host says added or modified
            return Refused("git_error")
        if entry.kind != "blob" or entry.mode == "120000":  # a submodule, or a symlink
            return Refused("binary_gold_patch")
        if entry.size == 0 and status == "added":  # an empty added file: C11's no_patch_text
            return Refused("no_patch_text")
        # The size comes from git before the bytes do: nothing over a cap is ever read.
        if entry.size is None or entry.size > blob_limit or total + entry.size > total_limit:
            return Refused("gold_too_large")
        data = git.blob_bytes(repo, entry.sha)
        total += len(data)
        fetched.append(Fetched(file.path, entry.mode, status, data))
    return tuple(fetched)


def materialize(tree: Path, fetched: Sequence[Fetched]) -> None:
    """Write ``fetched`` into a tree the text patches were applied to, so the patches plus
    the blobs rebuild the head tree: an added or modified file is written with its mode, a
    deleted one is removed. A path that could leave the tree raises."""
    for entry in fetched:
        if not _safe_path(entry.path):
            raise ValueError(f"a gold binary path must stay inside the tree, got {entry.path!r}")
        target = tree / entry.path
        if entry.status == "deleted":
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(entry.data)
        target.chmod(0o755 if entry.mode == "100755" else 0o644)
