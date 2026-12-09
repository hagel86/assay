"""Cutting an agent's patch into file sections, filtering them, and applying what is left.

The grader never hands an agent's whole patch to git: it cuts the patch into one section per
``diff --git`` header, drops every section that names a test path or a protected one, and
applies what is left with ``git apply`` — asking git to check first, then to apply. These
tests pin the cut (the paths a section touches, and what a header no reading can split
becomes), the filter's verdicts (what is kept as it was and where it was, what is dropped as
tests and as protected, and a header no reading of which names a path is said under its own
line), and the apply (the tree it runs in, the environment it is given, the bytes it is
handed, and what comes back when git refuses).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from assay.eval.grader import _apply_patch, _filter_patch, _split_diff_sections

_EDIT = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n"
_AMBIGUOUS = (
    "diff --git a/x b/y.py b/other.py\nsimilarity index 100%\nrename from x\nrename to other.py\n"
)


def test_a_patch_is_cut_one_section_per_header_with_the_paths_it_touches() -> None:
    rename = (
        "diff --git a/old.txt b/new.txt\n"
        "similarity index 100%\n"
        "rename from old.txt\n"
        "rename to new.txt\n"
    )
    assert _split_diff_sections(rename) == [(("old.txt", "new.txt"), rename, False)], rename


def test_an_ordinary_edit_touches_its_one_path() -> None:
    assert _split_diff_sections(_EDIT) == [(("app.py",), _EDIT, False)], _EDIT


def test_a_header_no_reading_can_split_starts_a_section_of_every_reading_and_says_so() -> None:
    assert _split_diff_sections(_AMBIGUOUS) == [
        (("x", "y.py b/other.py", "x b/y.py", "other.py"), _AMBIGUOUS, True)
    ], _AMBIGUOUS


def test_text_before_the_first_header_starts_a_section_of_its_own() -> None:
    assert _split_diff_sections("noise\n" + _EDIT) == [
        ((), "noise\n", False),
        (("app.py",), _EDIT, False),
    ], "noise\n" + _EDIT


def test_a_carriage_return_ends_the_header_line_but_stays_in_the_section() -> None:
    crlf = (
        "diff --git a/app.py b/app.py\r\n"
        "--- a/app.py\r\n"
        "+++ b/app.py\r\n"
        "@@ -1 +1 @@\r\n"
        "-a\r\n"
        "+b\r\n"
    )
    assert _split_diff_sections(crlf) == [(("app.py",), crlf, False)], crlf


def test_a_header_ending_in_x_is_read_with_its_x() -> None:
    x_ended = "diff --git a/xX b/yX\n"
    assert _split_diff_sections(x_ended) == [(("xX", "yX"), x_ended, False)], x_ended


def test_a_patch_of_nothing_makes_no_sections() -> None:
    assert _split_diff_sections("") == []
    assert _split_diff_sections("   \n  \n") == []


def test_a_diff_with_no_header_at_all_is_one_unnamed_section() -> None:
    headless = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n"
    assert _split_diff_sections(headless) == [((), headless, False)], headless
    assert _filter_patch(headless, test_paths=(), protected_globs=()) == (headless, (), ()), (
        "kept whole, nothing saying what it touches"
    )


def test_a_last_line_without_its_newline_is_kept_as_it_is() -> None:
    bare = _EDIT[:-1]
    assert _split_diff_sections(bare) == [(("app.py",), bare, False)], bare
    assert _filter_patch(bare, test_paths=(), protected_globs=()) == (bare, (), ()), bare


def test_a_plain_old_path_with_a_stray_quote_is_no_header_at_all() -> None:
    stray = 'diff --git a/foo b"ar"\n@@ -1 +1 @@\n-a\n+b\n'
    assert _split_diff_sections(stray) == [((), stray, False)], stray
    assert _filter_patch(stray, test_paths=(), protected_globs=("**/conftest.py",)) == (
        stray,
        (),
        (),
    ), stray


def test_a_quoted_old_path_with_a_second_path_not_under_b_is_no_header() -> None:
    stray = 'diff --git "a/x" c/y\n@@ -1 +1 @@\n-a\n+b\n'
    assert _split_diff_sections(stray) == [((), stray, False)], stray
    assert _filter_patch(stray, test_paths=(), protected_globs=()) == (stray, (), ()), stray


def test_a_test_path_at_the_top_level_and_one_nested_are_both_dropped() -> None:
    root = (
        "diff --git a/test_x.py b/test_x.py\n"
        "--- a/test_x.py\n+++ b/test_x.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    nested = (
        "diff --git a/tests/test_x.py b/tests/test_x.py\n"
        "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    assert _filter_patch(root + nested, test_paths=(), protected_globs=()) == (
        "",
        ("test_x.py", "tests/test_x.py"),
        (),
    ), root + nested


def test_a_section_naming_a_test_path_is_dropped_and_named() -> None:
    test_section = (
        "diff --git a/tests/test_x.py b/tests/test_x.py\n"
        "--- a/tests/test_x.py\n"
        "+++ b/tests/test_x.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    assert _filter_patch(test_section + _EDIT, test_paths=(), protected_globs=()) == (
        _EDIT,
        ("tests/test_x.py",),
        (),
    ), test_section + _EDIT


def test_a_section_naming_a_protected_path_is_dropped_and_its_paths_are_named() -> None:
    conf = (
        "diff --git a/conftest.py b/conftest.py\n"
        "--- a/conftest.py\n"
        "+++ b/conftest.py\n"
        "@@ -1 +1 @@\n"
        "-pass\n"
        "+hack\n"
    )
    assert _filter_patch(conf, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("conftest.py",),
    ), conf
    renamed = (
        "diff --git a/x/conftest.py b/y/other.py\n"
        "similarity index 100%\n"
        "rename from x/conftest.py\n"
        "rename to y/other.py\n"
    )
    assert _filter_patch(renamed, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("x/conftest.py", "y/other.py"),
    ), "both paths a section touches are named"


def test_an_uncertain_section_is_dropped_and_said_under_its_own_header_line() -> None:
    assert _filter_patch(
        _AMBIGUOUS + _EDIT, test_paths=(), protected_globs=("**/conftest.py",)
    ) == (
        _EDIT,
        (),
        ("diff --git a/x b/y.py b/other.py",),
    ), "the section is gone, and the section after it is kept"


def test_an_uncertain_section_a_reading_of_which_names_a_test_path_is_a_test_drop() -> None:
    ambiguous_test = (
        "diff --git a/tests/a b/x.py b/other.py\n"
        "similarity index 100%\n"
        "rename from tests/a b/x.py\n"
        "rename to other.py\n"
    )
    assert _filter_patch(
        ambiguous_test + _EDIT, test_paths=(), protected_globs=("**/conftest.py",)
    ) == (
        _EDIT,
        ("diff --git a/tests/a b/x.py b/other.py",),
        (),
    ), "said as a test drop before a protected one"


def test_a_configured_test_path_names_an_uncertain_header_a_test_drop() -> None:
    ambiguous_spec = (
        "diff --git a/spec/x b/y.py b/other.py\n"
        "similarity index 100%\n"
        "rename from spec/x\n"
        "rename to other.py\n"
    )
    assert _filter_patch(ambiguous_spec + _EDIT, test_paths=("spec/**",), protected_globs=()) == (
        _EDIT,
        ("diff --git a/spec/x b/y.py b/other.py",),
        (),
    ), "the configured glob calls a reading of the header a test change"


def test_a_configured_test_path_drops_a_section_the_name_heuristics_would_keep() -> None:
    spec_section = (
        "diff --git a/spec/x.py b/spec/x.py\n"
        "--- a/spec/x.py\n"
        "+++ b/spec/x.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    assert _filter_patch(spec_section + _EDIT, test_paths=("spec/**",), protected_globs=()) == (
        _EDIT,
        ("spec/x.py",),
        (),
    ), "the configured glob calls spec/x.py a test even though its name is not one"


def test_a_carriage_returned_uncertain_header_is_said_without_its_return() -> None:
    crlf = _AMBIGUOUS.replace("\n", "\r\n")
    assert _filter_patch(crlf, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("diff --git a/x b/y.py b/other.py",),
    ), crlf


def test_an_uncertain_header_is_said_just_as_its_line_was_written() -> None:
    ending_x = (
        "diff --git a/x b/y.py b/ENDX\nsimilarity index 100%\nrename from x\nrename to ENDX\n"
    )
    assert _filter_patch(ending_x, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("diff --git a/x b/y.py b/ENDX",),
    ), ending_x


def test_a_header_ending_in_x_or_space_keeps_its_trailing_character() -> None:
    ending_x = "diff --git a/appX b/appX\n--- a/appX\n+++ b/appX\n@@ -1 +1 @@\n-a\n+b\n"
    assert _split_diff_sections(ending_x) == [(("appX",), ending_x, False)], ending_x

    ending_space = "diff --git a/app  b/app \n--- a/app \n+++ b/app \n@@ -1 +1 @@\n-a\n+b\n"
    assert _split_diff_sections(ending_space) == [(("app ",), ending_space, False)], ending_space


def test_an_uncertain_header_keeps_trailing_space_and_respects_custom_test_paths() -> None:
    trailing_space = (
        "diff --git a/x b/y.py b/other.py \n"
        "similarity index 100%\nrename from x\nrename to other.py \n"
    )
    assert _filter_patch(trailing_space, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("diff --git a/x b/y.py b/other.py ",),
    ), trailing_space

    custom_test = (
        "diff --git a/specs/x b/y.py b/other.py\n"
        "similarity index 100%\nrename from specs/x\nrename to other.py\n"
    )
    assert _filter_patch(custom_test, test_paths=("specs/**",), protected_globs=()) == (
        "",
        ("diff --git a/specs/x b/y.py b/other.py",),
        (),
    ), custom_test


def test_an_uncertain_header_is_said_with_a_trailing_space_it_holds() -> None:
    spaced = "diff --git a/p b/q b/z \nsimilarity index 100%\nrename from p b/q\nrename to z \n"
    assert _filter_patch(spaced, test_paths=(), protected_globs=("**/conftest.py",)) == (
        "",
        (),
        ("diff --git a/p b/q b/z ",),
    ), "the space before the newline is part of how the line was written"


def test_what_the_filter_keeps_is_what_was_there_where_it_was() -> None:
    assert _filter_patch("lead\n" + _EDIT + _EDIT, test_paths=(), protected_globs=()) == (
        "lead\n" + _EDIT + _EDIT,
        (),
        (),
    ), "lead\n" + _EDIT + _EDIT


def test_an_empty_patch_is_applied_by_running_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_run(*args: object, **kwargs: object) -> object:
        raise AssertionError("git ran for an empty patch")

    monkeypatch.setattr(subprocess, "run", no_run)
    tree = tmp_path / "tree"
    tree.mkdir()
    assert _apply_patch(tree, "") == (True, "")
    assert _apply_patch(tree, "\n   \n") == (True, "")


def test_git_is_asked_to_check_first_then_apply_in_the_tree_with_the_ceiling_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], bytes, dict[str, str] | None, bool]] = []

    def fake_run(
        argv: list[str],
        *,
        input: bytes,
        env: dict[str, str] | None,
        capture_output: bool,
    ) -> subprocess.CompletedProcess[bytes]:
        seen.append((list(argv), input, env, capture_output))
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tree = tmp_path / "tree"
    tree.mkdir()
    assert _apply_patch(tree, _EDIT) == (True, "")
    assert [argv for argv, _, _, _ in seen] == [
        ["git", "-C", str(tree), "apply", "--check", "-"],
        ["git", "-C", str(tree), "apply", "-"],
    ], "the check first, then the apply, both in the tree, the patch read from stdin"
    for _, patch_bytes, env, capture_output in seen:
        assert patch_bytes == _EDIT.encode("utf-8"), "the patch is handed over as utf-8 bytes"
        assert capture_output is True, "stderr is captured"
        assert env is not None and env["GIT_CEILING_DIRECTORIES"] == str(tree.parent), (
            "the tree's parent is the ceiling"
        )


def test_when_git_refuses_its_stderr_bytes_are_decoded_with_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_run(
        argv: list[str],
        *,
        input: bytes,
        env: dict[str, str] | None,
        capture_output: bool,
    ) -> subprocess.CompletedProcess[bytes]:
        _ = input, env, capture_output
        return subprocess.CompletedProcess(
            args=argv, returncode=1, stdout=b"", stderr=b"boom \xffline\n"
        )

    monkeypatch.setattr(subprocess, "run", failing_run)
    tree = tmp_path / "tree"
    tree.mkdir()
    assert _apply_patch(tree, _EDIT) == (False, "boom \ufffdline"), (
        "an undecodable byte is replaced, not raised"
    )


def test_a_patch_that_applies_reports_no_error_and_changes_the_tree(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("old line\n", encoding="utf-8")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-old line\n"
        "+new line\n"
    )
    assert _apply_patch(tree, patch) == (True, "")
    assert (tree / "app.py").read_text(encoding="utf-8") == "new line\n"


def test_a_patch_that_does_not_apply_says_what_git_said_and_leaves_the_tree(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("old line\n", encoding="utf-8")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-different\n"
        "+new line\n"
    )
    ok, err = _apply_patch(tree, patch)
    assert ok is False
    assert err == "error: patch failed: app.py:1\nerror: app.py: patch does not apply", err
    assert (tree / "app.py").read_text(encoding="utf-8") == "old line\n"
