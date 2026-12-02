"""Splitting a pull's files into a test patch and a gold patch (COLLECTOR 5.3)."""

from __future__ import annotations

import pytest

from assay.collect.diffsplit import Rejected, Split, split_diff
from assay.sources.base import PatchFile

HUNK = "@@ -1 +1 @@\n-a\n+b\n"


def make_file(
    path: str, status: str = "modified", diff: str | None = HUNK, **extra: object
) -> PatchFile:
    fields: dict[str, object] = {
        "path": path,
        "status": status,
        "before_blob": "41ab" * 5,
        "after_blob": "7d10" * 5,
        "is_binary": False,
        "diff": diff,
    }
    fields.update(extra)
    return PatchFile(**fields)  # type: ignore[arg-type]


def binary(path: str) -> PatchFile:
    return make_file(path, diff=None, is_binary=True)


def modified_block(path: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{HUNK}"


def split(*files: PatchFile, test_paths: tuple[str, ...] = ()) -> Split:
    result = split_diff(files, test_paths)
    assert isinstance(result, Split), result
    return result


def rejection(*files: PatchFile, test_paths: tuple[str, ...] = ()) -> str:
    result = split_diff(files, test_paths)
    assert isinstance(result, Rejected), result
    return result.code


def test_test_paths_go_to_the_test_patch_and_the_rest_to_gold_in_file_order() -> None:
    result = split(
        make_file("src/a.py"),
        make_file("tests/test_a.py"),
        make_file("contest/a.py"),
        make_file("pkg/test_x.py"),
        make_file("src/b.py"),
    )

    assert result.test_patch == modified_block("tests/test_a.py") + modified_block("pkg/test_x.py")
    assert result.gold_patch == (
        modified_block("src/a.py") + modified_block("contest/a.py") + modified_block("src/b.py")
    )


def test_each_patch_starts_with_a_git_header() -> None:
    result = split(make_file("src/a.py"), make_file("e2e/x.js"))

    assert result.test_patch.startswith("diff --git ")
    assert result.gold_patch.startswith("diff --git ")


def test_configured_test_paths_replace_the_default_matcher() -> None:
    result = split(make_file("tests/test_a.py"), make_file("spec/a.rb"), test_paths=("spec/**",))

    assert result.test_patch == modified_block("spec/a.rb")
    assert result.gold_patch == modified_block("tests/test_a.py")


def test_an_added_file_has_a_new_file_header() -> None:
    result = split(make_file("src/new.py", "added"), make_file("tests/test_a.py"))

    assert result.gold_patch == (
        "diff --git a/src/new.py b/src/new.py\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/src/new.py\n{HUNK}"
    )


def test_a_removed_file_has_a_deleted_file_header() -> None:
    result = split(make_file("src/old.py", "removed"), make_file("tests/test_a.py"))

    assert result.gold_patch == (
        "diff --git a/src/old.py b/src/old.py\ndeleted file mode 100644\n"
        f"--- a/src/old.py\n+++ /dev/null\n{HUNK}"
    )


def test_a_renamed_file_names_both_paths() -> None:
    renamed = make_file("src/new.py", "renamed", previous_filename="src/old.py")

    result = split(renamed, make_file("tests/test_a.py"))

    assert result.gold_patch == (
        "diff --git a/src/old.py b/src/new.py\nrename from src/old.py\nrename to src/new.py\n"
        f"--- a/src/old.py\n+++ b/src/new.py\n{HUNK}"
    )


def test_a_renamed_file_is_classified_by_its_new_path() -> None:
    renamed = make_file("tests/test_new.py", "renamed", previous_filename="src/old.py")

    result = split(renamed, make_file("src/a.py"))

    assert result.test_patch.startswith("diff --git a/src/old.py b/tests/test_new.py\n")
    assert result.gold_patch == modified_block("src/a.py")


def test_a_renamed_file_without_its_old_name_is_refused() -> None:
    with pytest.raises(ValueError, match="previous_filename"):
        split_diff([make_file("src/new.py", "renamed"), make_file("tests/test_a.py")])


def test_a_diff_the_host_returned_without_a_final_newline_gets_one() -> None:
    bare = "@@ -1 +1 @@\n-a\n+b"

    result = split(make_file("src/a.py", diff=bare), make_file("tests/test_a.py", diff=bare))

    assert result.gold_patch.endswith("+b\n")
    assert not result.gold_patch.endswith("\n\n")
    assert result.test_patch.endswith("+b\n")


def test_a_diff_that_already_ends_in_a_newline_is_not_given_another() -> None:
    result = split(make_file("src/a.py"), make_file("tests/test_a.py"))

    assert result.gold_patch.endswith("+b\n")
    assert not result.gold_patch.endswith("\n\n")


def test_no_gold_file_is_an_empty_gold_patch() -> None:
    assert rejection(make_file("tests/test_a.py"), make_file("e2e/x.js")) == "empty_gold_patch"


def test_no_test_file_is_an_empty_test_patch() -> None:
    assert rejection(make_file("src/a.py"), make_file("contest/a.py")) == "empty_test_patch"


def test_no_files_at_all_is_reported_as_an_empty_gold_patch() -> None:
    assert rejection() == "empty_gold_patch"


def test_a_binary_test_file_rejects_the_pull() -> None:
    assert rejection(make_file("src/a.py"), binary("tests/data.png")) == "binary_test_patch"


def test_a_binary_gold_file_rejects_the_pull() -> None:
    assert rejection(binary("assets/logo.png"), make_file("tests/test_a.py")) == "binary_gold_patch"


def test_a_binary_test_file_is_reported_before_a_binary_gold_file() -> None:
    files = (binary("assets/logo.png"), binary("tests/data.png"))

    assert rejection(*files) == "binary_test_patch"


def test_an_empty_patch_is_reported_before_a_binary_file() -> None:
    assert rejection(binary("tests/data.png")) == "empty_gold_patch"
    assert rejection(binary("assets/logo.png")) == "empty_test_patch"


@pytest.mark.parametrize("diff", [None, ""], ids=["none", "empty"])
def test_a_text_file_with_no_diff_text_is_treated_as_binary(diff: str | None) -> None:
    assert rejection(make_file("src/a.py", diff=diff), make_file("tests/test_a.py")) == (
        "binary_gold_patch"
    )
    assert rejection(make_file("src/a.py"), make_file("tests/test_a.py", diff=diff)) == (
        "binary_test_patch"
    )
