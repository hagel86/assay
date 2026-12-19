"""Split a pull's diff into a test patch and a gold patch (COLLECTOR 5.3).

Each changed file goes to the test side when its new path matches
:func:`assay.collect.paths.is_test_path` (the metadata gate's matcher) and to the gold side
otherwise. A pull is rejected with the first code that applies: ``empty_gold_patch`` when
the gold side is empty (a pull with no test-side file never gets here — the metadata gate
rejects it as ``no_test_change`` first), ``mode_change`` when any file is a mode-only change
(GitHub's ``changed`` status, which carries no patch), ``binary_test_patch`` when a binary file
is on the test side, ``binary_gold_patch`` when a gold file without patch text is not marked
binary; otherwise each side is rendered as git-style patch text, one block per file in input
order. A gold file the host marks binary (E5) is no rejection: it lands in the split's
``gold_binaries`` for the head fetch, with no text block of its own. Paths that a C string
could not carry verbatim are C-quoted in the header lines, exactly as git quotes them.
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
    # The gold side's binary files (E5): no text block of their own, fetched at head_sha
    # instead of rejecting the pull.
    gold_binaries: tuple[PatchFile, ...] = ()
    # The gold-side paths whose added lines hold a test or a doctest (COLLECTOR 5.3), each
    # once, in the order of the gold patch: the flag that sends the pull to review.
    ambiguous: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rejected:
    code: str


def _is_binary(file: PatchFile) -> bool:
    """No diff text means binary: the host omits it for binary files (``PatchFile`` makes
    ``is_binary`` imply no diff), and a file with none cannot be trusted either."""
    return not file.diff


_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\a": "\\a",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\v": "\\v",
    "\f": "\\f",
    "\r": "\\r",
}


def _quote(path: str) -> str:
    """C-quote a path the way git does: only when it holds ``"``, ``\\`` or a control
    character; spaces and non-ASCII letters stay as they are."""
    if not any(char in _SHORT_ESCAPES or ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        return path
    quoted = ['"']
    for char in path:
        if char in _SHORT_ESCAPES:
            quoted.append(_SHORT_ESCAPES[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            quoted.append(f"\\{ord(char):03o}")
        else:
            quoted.append(char)
    quoted.append('"')
    return "".join(quoted)


def _block(file: PatchFile) -> str:
    """One git-style block: the header the status calls for, then the hunks."""
    diff = file.diff
    assert diff is not None  # binary files are rejected before any block is rendered
    if not diff.endswith("\n"):
        diff += "\n"
    path = file.path
    if file.status == "renamed":
        old = file.previous_filename
        assert old is not None  # PatchFile requires a previous_filename for a renamed file
        a_old, b_new = _quote(f"a/{old}"), _quote(f"b/{path}")
        return (
            f"diff --git {a_old} {b_new}\n"
            f"rename from {_quote(old)}\n"
            f"rename to {_quote(path)}\n"
            f"--- {a_old}\n"
            f"+++ {b_new}\n"
            f"{diff}"
        )
    a_path, b_path = _quote(f"a/{path}"), _quote(f"b/{path}")
    if file.status == "added":
        return (
            f"diff --git {a_path} {b_path}\n"
            f"new file mode 100644\n"
            f"--- /dev/null\n"
            f"+++ {b_path}\n"
            f"{diff}"
        )
    if file.status == "removed":
        return (
            f"diff --git {a_path} {b_path}\n"
            f"deleted file mode 100644\n"
            f"--- {a_path}\n"
            f"+++ /dev/null\n"
            f"{diff}"
        )
    return f"diff --git {a_path} {b_path}\n--- {a_path}\n+++ {b_path}\n{diff}"


def split_diff(files: Sequence[PatchFile], test_paths: Sequence[str] = ()) -> Split | Rejected:
    tests = [file for file in files if is_test_path(file.path, test_paths)]
    gold = [file for file in files if not is_test_path(file.path, test_paths)]
    if not gold:
        return Rejected("empty_gold_patch")
    if any(file.status == "changed" for file in files):
        return Rejected("mode_change")
    if any(_is_binary(file) for file in tests):
        return Rejected("binary_test_patch")
    # A gold file without patch text that the host does not call binary — a pure rename,
    # an empty added file, a textless removal — still rejects as ``binary_gold_patch``;
    # the pipeline re-reads that code as ``no_patch_text``. One the host does call binary
    # (E5) is no rejection: it becomes a ``gold_binaries`` entry for the head fetch, and
    # no text block is rendered for it.
    if any(not file.diff and not file.is_binary for file in gold):
        return Rejected("binary_gold_patch")
    gold_binaries = tuple(file for file in gold if file.is_binary)
    return Split(
        test_patch="".join(_block(file) for file in tests),
        gold_patch="".join(_block(file) for file in gold if not file.is_binary),
        gold_binaries=gold_binaries,
    )
