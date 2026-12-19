"""Survivors of the diff split that the change's whole-file selection made its own.

The split's path-quoting helper is unchanged, but the file it lives in is judged whole
now, so its survivors are closed here, in a file of the change's own: a space stays
verbatim inside the C quotes even when the control character beside it is what brought
the quoting on.
"""

from __future__ import annotations

from test_collect_diffsplit import HUNK, make_file, split

from assay.sources.base import PatchFile


def test_a_quoted_path_keeps_its_spaces_literal_beside_a_control_character() -> None:
    # A space is quoted by nothing: it stays verbatim inside the quotes even when the
    # path's control character is what brought the quoting on.
    files: tuple[PatchFile, ...] = (
        make_file("src/a b\x01c.py", diff=HUNK),
        make_file("tests/test_a.py"),
    )
    result = split(*files)

    assert 'diff --git "a/src/a b\\001c.py" "b/src/a b\\001c.py"' in result.gold_patch
