"""Split a pull's diff into a test patch and a gold patch (COLLECTOR 5.3).

Each changed file goes to the test side when its new path matches
:func:`assay.collect.paths.is_test_path` (the metadata gate's matcher) and to the gold side
otherwise. A pull with an empty side, or with a binary file on either side, is rejected with a
code; otherwise each side is rendered as git-style patch text, one block per file in input
order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from assay.collect.paths import is_test_path
from assay.sources.base import PatchFile


@dataclass(frozen=True)
class Split:
    test_patch: str
    gold_patch: str


@dataclass(frozen=True)
class Rejected:
    code: str


def _is_binary(file: PatchFile) -> bool:
    """No diff text means binary: the host omits it for binary files (``PatchFile`` makes
    ``is_binary`` imply no diff), and a file with none cannot be trusted either."""
    return not file.diff


def _block(file: PatchFile) -> str:
    """One git-style block: the header the status calls for, then the hunks."""
    diff = file.diff
    assert diff is not None  # binary files are rejected before any block is rendered
    if not diff.endswith("\n"):
        diff += "\n"
    path = file.path
    if file.status == "renamed":
        old = file.previous_filename
        if old is None:
            raise ValueError(f"a renamed file needs a previous_filename: {path}")
        return (
            f"diff --git a/{old} b/{path}\n"
            f"rename from {old}\n"
            f"rename to {path}\n"
            f"--- a/{old}\n"
            f"+++ b/{path}\n"
            f"{diff}"
        )
    if file.status == "added":
        return (
            f"diff --git a/{path} b/{path}\n"
            f"new file mode 100644\n"
            f"--- /dev/null\n"
            f"+++ b/{path}\n"
            f"{diff}"
        )
    if file.status == "removed":
        return (
            f"diff --git a/{path} b/{path}\n"
            f"deleted file mode 100644\n"
            f"--- a/{path}\n"
            f"+++ /dev/null\n"
            f"{diff}"
        )
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{diff}"


def split_diff(files: Sequence[PatchFile], test_paths: Sequence[str] = ()) -> Split | Rejected:
    tests = [file for file in files if is_test_path(file.path, test_paths)]
    gold = [file for file in files if not is_test_path(file.path, test_paths)]
    if not gold:
        return Rejected("empty_gold_patch")
    if not tests:
        return Rejected("empty_test_patch")
    if any(_is_binary(file) for file in tests):
        return Rejected("binary_test_patch")
    if any(_is_binary(file) for file in gold):
        return Rejected("binary_gold_patch")
    return Split(
        test_patch="".join(_block(file) for file in tests),
        gold_patch="".join(_block(file) for file in gold),
    )
