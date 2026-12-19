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

On top of the path-only split, the added lines of each gold-side file are read for a test
or a doctest, and the paths that hold one are the split's ``ambiguous``: the flag that
sends the pull to review (COLLECTOR 5.3) instead of admitting it unseen. The patches
themselves never move and are byte for byte what the path-only split renders.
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


# The ways a test is written, read the same way in every file (COLLECTOR 5.3): nothing is
# keyed on the file's extension or on one ecosystem's parser. This is a heuristic that
# sends a pull to a person, not a proof: a line a `#` comment opens or a line a
# triple-quoted string holds is not read for the names, and what such a form hides is the
# review checklist's to catch.

# A bare call of test( or describe( at the start of a statement, as the JavaScript runners
# are written.
_TEST_CALLS = ("test(", "describe(")

# The two three-quote markers a block string opens and closes with.
_DOUBLE = '"""'
_SINGLE = "'''"

# A test attribute, annotation, decorator or macro alone on its line, read exactly as
# written. The bracketed Rust attributes stand first: a line they open is no `#` comment.
# `@pytest.` is the one token that matches whatever follows the dot.
_TEST_ATTRIBUTES = (
    "#[test]",
    "#[cfg(test)]",
    "@Test",
    "@test",
    "[Fact]",
    "[Theory]",
    "[Test]",
    "[TestMethod]",
)

# The one attribute prefix: anything after the dot.
_TEST_ATTRIBUTE_PREFIX = "@pytest."

# The C and C++ test macros, at the start of a line.
_TEST_MACROS = ("TEST(", "TEST_F(", "TEST_P(")


def _names_test(name: str) -> bool:
    """Whether an identifier names a test: ``test_...``, or a capital after ``test`` or
    after ``Test`` — ``testLogin``, ``TestParse``. ``testing`` names none, and neither
    does a word that merely ends in ``test``."""
    return name.startswith("test_") or (
        len(name) > 4 and name[4].isupper() and (name.startswith("test") or name.startswith("Test"))
    )


def _declares_test(content: str) -> bool:
    """Whether the line declares or passes a test by name: an identifier that names a
    test, immediately before a ``(``, and after no dot — ``self.test(`` calls a method,
    it declares none."""
    index = content.find("(")
    while index != -1:
        start = index
        while start > 0 and (content[start - 1].isalnum() or content[start - 1] == "_"):
            start -= 1
        name = content[start:index]
        if name and (start == 0 or content[start - 1] != ".") and _names_test(name):
            return True
        index = content.find("(", index + 1)
    return False


def _calls_test(content: str) -> bool:
    """Whether the line opens a statement with a bare ``test(`` or ``describe(`` call:
    the line's first word, or the first word after ``;``, ``{`` or ``}``."""
    for call in _TEST_CALLS:
        index = content.find(call)
        while index != -1:
            before = index - 1
            while before >= 0 and content[before] in " \t":
                before -= 1
            if (
                before < 0
                or content[before] == ";"
                or content[before] == "{"
                or content[before] == "}"
            ):
                return True
            index = content.find(call, index + 1)
    return False


def _strings_after(line: str, inside: str | None) -> str | None:
    """The triple-quoted string ``line`` leaves open, given the one the lines before it
    held. Only the two three-quote markers count: a heuristic's state, not a parser's.
    The scan carries its position, so a marker-dense line is read in one pass."""
    position = 0
    while True:
        if inside is None:
            double = line.find(_DOUBLE, position)
            single = line.find(_SINGLE, position)
            if double == -1 and single == -1:
                return None
            if double == -1 or (single != -1 and single < double):
                inside, position = _SINGLE, single + len(_SINGLE)
            else:
                inside, position = _DOUBLE, double + len(_DOUBLE)
        else:
            marker = inside
            closed = line.find(marker, position)
            if closed == -1:
                return inside
            inside, position = None, closed + len(marker)


def _line_holds_test(content: str, inside: str | None) -> bool:
    """Whether one added line's text reads as a test or a doctest, given the triple-quoted
    string ``inside`` the lines before it opened. A doctest prompt is read inside a string
    too — a doctest lives in a docstring."""
    stripped = content.strip()
    if stripped in _TEST_ATTRIBUTES or stripped.startswith(_TEST_ATTRIBUTE_PREFIX):
        return True
    if stripped.startswith("#"):
        return False
    if stripped.startswith(">>> "):
        return True
    if inside is not None:
        return False
    return _declares_test(content) or _calls_test(content) or stripped.startswith(_TEST_MACROS)


def _holds_inline_test(file: PatchFile) -> bool:
    """Whether the added lines of a gold file's patch hold a test or a doctest (COLLECTOR
    5.3). Only added lines are read — a line starting with ``+`` that is not the ``+++``
    header — and a removed line opens no string: it stands in no file the patch builds."""
    diff = file.diff
    assert diff is not None  # a gold file without patch text was rejected before this
    inside: str | None = None
    for line in diff.split("\n"):
        if line.startswith("+") and not line.startswith("+++"):
            if _line_holds_test(line[1:], inside):
                return True
        if not line.startswith("-"):
            inside = _strings_after(line, inside)
    return False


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
        ambiguous=tuple(
            dict.fromkeys(
                file.path for file in gold if not file.is_binary and _holds_inline_test(file)
            )
        ),
    )
