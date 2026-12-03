"""Splitting a pull's files into a test patch and a gold patch (COLLECTOR 5.3)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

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


def test_a_renamed_file_without_its_old_name_cannot_be_built() -> None:
    with pytest.raises(ValueError, match="previous_filename"):
        make_file("src/new.py", "renamed")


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


def test_a_binary_gold_file_passes_the_split_as_a_fetchable_entry() -> None:
    # E5: a binary file on the gold side is no longer a rejection; the split hands it to
    # the head fetch instead, and renders no text block for it.
    logo = binary("assets/logo.png")

    result = split(logo, make_file("tests/test_a.py"))

    assert result.gold_binaries == (logo,)
    assert result.gold_patch == ""
    assert result.test_patch == modified_block("tests/test_a.py")


def test_a_text_split_carries_no_gold_binaries() -> None:
    result = split(make_file("src/a.py"), make_file("tests/test_a.py"))

    assert result.gold_binaries == ()


def test_a_renamed_binary_gold_file_passes_the_split_too() -> None:
    # A rename of a binary file also lands in gold_binaries: whether it can become an
    # entry is the fetch's call (a rename has no content entry of its own), not the
    # split's.
    renamed = make_file(
        "src/logo.png", status="renamed", previous_filename="src/old.png", diff=None, is_binary=True
    )

    result = split(renamed, make_file("tests/test_a.py"))

    assert result.gold_binaries == (renamed,)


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


def test_a_binary_file_among_text_files_on_the_test_side_rejects_the_pull() -> None:
    code = rejection(make_file("src/a.py"), make_file("tests/test_a.py"), binary("tests/data.png"))

    assert code == "binary_test_patch"


def test_a_binary_file_among_text_files_on_the_gold_side_is_an_entry_beside_their_blocks() -> None:
    result = split(make_file("src/a.py"), binary("src/logo.png"), make_file("tests/test_a.py"))

    assert result.gold_binaries == (binary("src/logo.png"),)
    assert result.gold_patch == modified_block("src/a.py")
    assert result.test_patch == modified_block("tests/test_a.py")


QUOTED = [
    ("a\tb.py", '"%s\\tb.py"'),
    ("a\nb.py", '"%s\\nb.py"'),
    ('a"b.py', '"%s\\"b.py"'),
    ("a\\b.py", '"%s\\\\b.py"'),
    ("a\x01b.py", '"%s\\001b.py"'),
    ("a\x7fb.py", '"%s\\177b.py"'),
    ("a\ab.py", '"%s\\ab.py"'),
    ("a\bb.py", '"%s\\bb.py"'),
    ("a\fb.py", '"%s\\fb.py"'),
    ("a\vb.py", '"%s\\vb.py"'),
    ("a\rb.py", '"%s\\rb.py"'),
    ("a\x1fb.py", '"%s\\037b.py"'),
]


@pytest.mark.parametrize(("name", "template"), QUOTED)
def test_a_path_git_would_quote_is_c_quoted_in_every_header_line(name: str, template: str) -> None:
    path = f"src/{name}"
    quoted: Callable[[str], str] = lambda prefix: template.replace(  # noqa: E731
        "%s", f"{prefix}src/a", 1
    )

    result = split(make_file(path), make_file("tests/test_a.py"))

    assert result.gold_patch == (
        f"diff --git {quoted('a/')} {quoted('b/')}\n--- {quoted('a/')}\n+++ {quoted('b/')}\n{HUNK}"
    )


def test_a_quoted_added_removed_and_renamed_path_is_quoted_where_it_appears() -> None:
    result = split(
        make_file("src/a\tb.py", "added"),
        make_file("src/c\td.py", "removed"),
        make_file("src/e\tf.py", "renamed", previous_filename="src/plain.py"),
        make_file("src/plain2.py", "renamed", previous_filename="src/g\th.py"),
        make_file("tests/test_a.py"),
    )

    assert result.gold_patch == (
        'diff --git "a/src/a\\tb.py" "b/src/a\\tb.py"\nnew file mode 100644\n'
        f'--- /dev/null\n+++ "b/src/a\\tb.py"\n{HUNK}'
        'diff --git "a/src/c\\td.py" "b/src/c\\td.py"\ndeleted file mode 100644\n'
        f'--- "a/src/c\\td.py"\n+++ /dev/null\n{HUNK}'
        'diff --git a/src/plain.py "b/src/e\\tf.py"\nrename from src/plain.py\n'
        f'rename to "src/e\\tf.py"\n--- a/src/plain.py\n+++ "b/src/e\\tf.py"\n{HUNK}'
        'diff --git "a/src/g\\th.py" b/src/plain2.py\nrename from "src/g\\th.py"\n'
        f'rename to src/plain2.py\n--- "a/src/g\\th.py"\n+++ b/src/plain2.py\n{HUNK}'
    )


def test_spaces_and_non_ascii_letters_are_not_quoted() -> None:
    result = split(make_file("src/my file.py"), make_file("tests/caf\u00e9 test.py"))

    assert result.gold_patch == modified_block("src/my file.py")
    assert result.test_patch == modified_block("tests/caf\u00e9 test.py")


GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def run_git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "name",
    [
        "a\tb.py",
        "a\nb.py",
        'a"b.py',
        "a\\b.py",
        "a\ab.py",
        "a\bb.py",
        "a\fb.py",
        "a\vb.py",
        "a\rb.py",
        "a\x1fb.py",
        "a\x01b.py",
        "a\x7fb.py",
        "a b.py",
        "caf\u00e9.py",
    ],
)
def test_git_applies_the_patch_for_a_path_with_a_special_character(
    tmp_path: Path, name: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    for path in (f"src/{name}", f"src/gone-{name}", f"src/old-{name}", "tests/test_a.py"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("a\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "base")
    split_result = split(
        make_file(f"src/{name}"),
        make_file(f"src/new-{name}", "added", diff="@@ -0,0 +1 @@\n+hi\n"),
        make_file(f"src/gone-{name}", "removed", diff="@@ -1 +0,0 @@\n-a\n"),
        make_file(f"src/moved-{name}", "renamed", previous_filename=f"src/old-{name}"),
        make_file("tests/test_a.py"),
    )

    checked = run_git(repo, "apply", "--check", "-", stdin=split_result.gold_patch)
    assert checked.returncode == 0, checked.stderr
    applied = run_git(repo, "apply", "-", stdin=split_result.gold_patch)
    assert applied.returncode == 0, applied.stderr

    assert (repo / f"src/{name}").read_text() == "b\n"
    assert (repo / f"src/new-{name}").read_text() == "hi\n"
    assert not (repo / f"src/gone-{name}").exists()
    assert not (repo / f"src/old-{name}").exists()
    assert (repo / f"src/moved-{name}").read_text() == "b\n"


def mode_only(path: str) -> PatchFile:
    try:
        return make_file(path, "changed", diff=None)
    except ValueError as error:
        pytest.fail(f"a mode-only change could not be built: {error}")


def test_a_mode_only_change_on_the_gold_side_rejects_the_pull() -> None:
    code = rejection(mode_only("src/tool.sh"), make_file("src/a.py"), make_file("tests/test_a.py"))

    assert code == "mode_change"


def test_a_mode_only_change_on_the_test_side_rejects_the_pull() -> None:
    code = rejection(make_file("src/a.py"), make_file("tests/test_a.py"), mode_only("tests/run.sh"))

    assert code == "mode_change"


def test_a_mode_only_change_is_reported_before_a_binary_file() -> None:
    code = rejection(
        make_file("src/a.py"),
        binary("src/logo.png"),
        mode_only("tests/run.sh"),
        make_file("tests/test_a.py"),
    )

    assert code == "mode_change"


def test_an_empty_side_is_reported_before_a_mode_only_change() -> None:
    assert rejection(mode_only("src/tool.sh")) == "empty_test_patch"
    assert rejection(mode_only("tests/run.sh")) == "empty_gold_patch"
