"""Splitting a pull's files into a test patch and a gold patch (COLLECTOR 5.3)."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from assay.collect.diffsplit import Rejected, Split, _block, split_diff
from assay.collect.paths import is_test_path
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
    assert rejection(mode_only("tests/run.sh")) == "empty_gold_patch"


# --- the split_ambiguous heuristic (COLLECTOR 5.3): a gold file that holds a test ------------
#
# The split stays path-only and the patches stay what they were; on top of it the added
# lines of each gold-side file are read for a test or a doctest, and a pull whose gold side
# holds one is flagged `split_ambiguous`. The three conventions are read the same way in
# every file: nothing is keyed on the file's extension or on one ecosystem's parser. Only
# added lines count — a line starting with `+` that is not the `+++` header.


def gold_with(line: str) -> PatchFile:
    """A gold file whose one added line is ``line``."""
    return make_file("src/mod.py", diff=f"@@ -1 +1 @@\n+{line}\n")


HUNK_WITH_TEST = "@@ -1 +1 @@\n+def test_x():\n+b\n"

MARKERS = [
    # a test declared by name: an identifier that is test_..., testX... (a capital after
    # test) or TestX... (a capital after Test), followed by `(`
    ("def test_x():", True),
    ("test_x();", True),
    ("test_x(a", True),
    ("    def test_x():", True),
    ("func TestX(t *testing.T) {", True),
    ("void testLogin() {", True),
    ("fun testLogin() {", True),
    ("if (a) { test_x(b); f(c) }", True),
    # a bare call of test( or describe( at the start of a statement: the line's first
    # word, or the first word after `;`, `{` or `}`
    ("test('adds', () => {", True),
    ("describe('suite', () => {", True),
    ("}; test('after', () => {", True),
    ("{ test('inside', () => {})", True),
    ("} test('next', () => {", True),
    ("    test('indented', () => {", True),
    ("atest('x'); test('y'); z('test(')", True),
    # a test attribute, annotation, decorator or macro alone on its line
    ("@Test", True),
    ("@pytest.mark.x", True),
    ("@pytest.fixture", True),
    ("@test", True),
    ("#[test]", True),
    ("#[cfg(test)]", True),
    ("[Fact]", True),
    ("[Theory]", True),
    ("[Test]", True),
    ("[TestMethod]", True),
    # the C and C++ test macros at the start of a line
    ("TEST(MySuite, DoesThing);", True),
    ("TEST_F(MySuite, DoesThing) {", True),
    ("TEST_P(MySuite, DoesThing) {", True),
    # a doctest prompt
    (">>> print(add(1, 2))", True),
    ("    >>> print(add(1, 2))", True),
    # words that name no test
    ("testing()", False),
    ("Test", False),
    ("x = read('latest.py')", False),
    ("latest = load()", False),
    ("contest = load('contest/a.py')", False),
    ("self.test()", False),
    ("self.test_x()", False),
    (".test_x()", False),
    ("xtest('a')", False),
    ("Xtest('a')", False),
    ("@TestFactory", False),
    ("@testing.some", False),
    ("it('runs', () => {})", False),
    ("if it():", False),
    ("assert x == y", False),
    ("x = 1", False),
]


@pytest.mark.parametrize(("line", "holds_test"), MARKERS)
def test_a_gold_file_s_added_line_is_read_for_a_test(line: str, holds_test: bool) -> None:
    result = split(gold_with(line), make_file("tests/test_x.py"))

    assert (result.ambiguous == ("src/mod.py",)) is holds_test


def test_a_file_is_flagged_once_however_many_tests_it_holds() -> None:
    result = split(
        make_file("src/mod.py", diff="@@ -1 +1 @@\n+def test_a():\n+def test_b():\n"),
        make_file("tests/test_x.py"),
    )

    assert result.ambiguous == ("src/mod.py",)


def test_the_flagged_paths_come_in_the_gold_patch_s_order() -> None:
    result = split(
        make_file("src/b.py", diff=HUNK_WITH_TEST),
        make_file("src/a.py", diff=HUNK_WITH_TEST),
        make_file("tests/test_x.py"),
    )

    assert result.ambiguous == ("src/b.py", "src/a.py")


def test_a_path_the_gold_patch_names_twice_is_flagged_once() -> None:
    # No pull of a host can carry one path twice; the flag's comment says each once, and
    # the split keeps that true for the input all the same.
    result = split(
        make_file("src/mod.py", diff=HUNK_WITH_TEST),
        make_file("src/mod.py", diff=HUNK_WITH_TEST),
        make_file("tests/test_x.py"),
    )

    assert result.ambiguous == ("src/mod.py",)


def test_a_clean_pull_flags_nothing() -> None:
    result = split(make_file("src/a.py"), make_file("contest/a.py"), make_file("tests/test_a.py"))

    assert result.ambiguous == ()


def test_only_the_gold_side_s_added_lines_are_read() -> None:
    # A test-side file declares tests all day long; the flag is for a gold file that
    # holds one the path-only split missed.
    result = split(make_file("src/a.py"), make_file("tests/test_x.py", diff=HUNK_WITH_TEST))

    assert result.ambiguous == ()


def test_a_binary_gold_file_is_not_read() -> None:
    logo = binary("assets/logo.png")

    result = split(logo, make_file("tests/test_x.py"))

    assert result.ambiguous == ()
    assert result.gold_binaries == (logo,)


@pytest.mark.parametrize(
    "line",
    ["-def test_x():", " def test_x():", "\tdef test_x():"],
    ids=["removed", "context", "context-tab"],
)
def test_a_line_that_adds_nothing_never_flags(line: str) -> None:
    result = split(make_file("src/mod.py", diff=f"@@ -1 +1 @@\n{line}\n"), make_file("tests/x.py"))

    assert result.ambiguous == ()


@pytest.mark.parametrize(
    "header",
    ["+++ b/def test_x():", "+++ b/tests/test_x.py"],
    ids=["header-with-a-test-name", "header-with-a-test-path"],
)
def test_the_plus_plus_plus_header_is_not_an_added_line(header: str) -> None:
    result = split(
        make_file("src/mod.py", diff=f"@@ -1 +1 @@\n{header}\n+x = 1\n"), make_file("tests/x.py")
    )

    assert result.ambiguous == ()


def test_a_hash_comment_line_is_not_read_for_a_test() -> None:
    result = split(
        make_file("src/mod.py", diff="@@ -1 +1 @@\n+# def test_x():\n+x = 1\n"),
        make_file("tests/x.py"),
    )

    assert result.ambiguous == ()


def test_a_line_inside_a_triple_quoted_string_is_not_read_for_a_test() -> None:
    diff = '@@ -1,3 +1,4 @@\n+EXAMPLE = """\n+def test_x():\n+    pass\n+"""\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ()


def test_a_test_declared_after_the_string_closed_is_read() -> None:
    diff = '@@ -1,3 +1,5 @@\n+EXAMPLE = """\n+text\n+"""\n+def test_x():\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_string_a_removed_line_opened_shields_nothing() -> None:
    # The removed lines stand in no file the patch builds: the removal opens a string it
    # never closes, and the added test below is not inside it.
    diff = '@@ -1,2 +1,2 @@\n-EXAMPLE = """\n-more\n+def test_x():\n+    return 1\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_doctest_prompt_is_read_inside_a_docstring() -> None:
    diff = (
        "@@ -1,2 +1,7 @@\n"
        "+def add(a, b):\n"
        '+    """Add two numbers.\n'
        "+\n"
        "+    >>> print(add(1, 2))\n"
        '+    """\n'
        "+    return a + b\n"
    )

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_crlf_patch_is_read_the_same() -> None:
    result = split(
        make_file("src/mod.py", diff="@@ -1 +1 @@\r\n+def test_x():\r\n"), make_file("tests/x.py")
    )

    assert result.ambiguous == ("src/mod.py",)


def test_a_docstring_opened_and_closed_on_one_line_shields_nothing() -> None:
    diff = '@@ -1,2 +1,3 @@\n+EXAMPLE = """one line"""\n+def test_x():\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_single_quoted_block_shields_its_lines() -> None:
    diff = "@@ -1,3 +1,4 @@\n+DOC = '''\n+def test_x():\n+'''\n"

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ()


def test_a_test_declared_after_a_single_quoted_block_closed_is_read() -> None:
    diff = "@@ -1,2 +1,3 @@\n+DOC = '''one'''\n+def test_x():\n"

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_the_earlier_of_two_markers_on_one_line_is_the_one_that_opens() -> None:
    diff = "@@ -1,2 +1,3 @@\n+DOC = '''one \"\"\" two'''\n+def test_x():\n"

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_block_quoted_at_the_start_of_its_line_shields_the_next() -> None:
    diff = '@@ -1,3 +1,4 @@\n+"""\n+def test_x():\n+"""\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ()


def test_a_block_closed_by_its_neighbouring_marker_leaves_the_next_line_free() -> None:
    diff = "@@ -1,2 +1,3 @@\n+''''''\n+def test_x():\n"

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


def test_a_marker_the_line_leaves_open_shields_the_next_line() -> None:
    diff = '@@ -1,2 +1,3 @@\n+A = """x""" y """z\n+def test_x():\n'

    result = split(make_file("src/mod.py", diff=diff), make_file("tests/x.py"))

    assert result.ambiguous == ()


def test_a_diff_the_host_sent_without_hunk_headers_is_still_read() -> None:
    result = split(make_file("src/mod.py", diff="+def test_x():\n"), make_file("tests/x.py"))

    assert result.ambiguous == ("src/mod.py",)


# the laws: the flag is an annotation the patches do not feel, whatever the files are

_PATHS = st.sampled_from(
    ["src/a.py", "src/b.py", "contest/x.py", "docs/readme.md", "tests/test_a.py", "tests/test_b.py"]
)
_DIFFS = st.sampled_from(
    [
        HUNK,
        HUNK_WITH_TEST,
        '@@ -1,2 +1,3 @@\n+EXAMPLE = """\n+def test_x():\n+"""\n+b\n',
        "@@ -1 +1 @@\n context\n",
        "@@ -1 +0,0 @@\n-a\n",
    ]
)
_FILES = st.lists(st.tuples(_PATHS, _DIFFS), max_size=5).map(
    lambda entries: [*entries, ("docs/readme.md", HUNK)]  # a gold file under the default paths
)


@given(entries=_FILES)
@example(entries=[("src/a.py", HUNK)])
def test_the_patches_stay_the_unchanged_rendering_of_the_files(
    entries: list[tuple[str, str]],
) -> None:
    # The flag is computed over the same bytes the patches are built from and moves
    # nothing: the three patches are what the unchanged block writer renders, for any
    # list of files, with the flag computed or not.
    files = [make_file(path, diff=diff) for path, diff in entries]
    result = split_diff(files)
    assert isinstance(result, Split), result
    tests = [file for file in files if is_test_path(file.path)]
    gold = [file for file in files if not is_test_path(file.path)]

    assert result.test_patch == "".join(_block(file) for file in tests)
    assert result.gold_patch == "".join(_block(file) for file in gold if not file.is_binary)
    assert result.gold_binaries == ()
    assert set(result.ambiguous) <= {file.path for file in gold}


@given(
    entries=st.lists(st.tuples(_PATHS, _DIFFS), max_size=5).map(
        # a gold file under any of the configured globs below
        lambda entries: [*entries, ("src/keeper.py", HUNK)]
    ),
    configured=st.lists(
        st.sampled_from(["docs/**", "**/*.md", "contest/**"]), max_size=2, unique=True
    ),
)
def test_every_flagged_path_is_a_gold_path(
    entries: list[tuple[str, str]], configured: list[str]
) -> None:
    files = [make_file(path, diff=diff) for path, diff in entries]
    result = split_diff(files, configured)
    assert isinstance(result, Split), result

    assert all(not is_test_path(path, configured) for path in result.ambiguous)


_NO_ADD_LINES = st.lists(
    st.sampled_from(
        [
            "-def test_x():",
            " def test_x():",
            "-a",
            " b",
            "@@ -1,2 +1,2 @@",
            "\\ No newline at end of file",
        ]
    ),
    min_size=1,
    max_size=10,
)


@given(lines=_NO_ADD_LINES)
def test_a_file_that_adds_no_line_is_never_flagged(lines: list[str]) -> None:
    result = split_diff([make_file("src/mod.py", diff="\n".join(lines) + "\n")])

    assert isinstance(result, Split), result
    assert result.ambiguous == ()


_PATCH_TOKENS = st.sampled_from(
    [
        "+def test_x():",
        "+",
        "-a",
        " ",
        "@@ -1 +1 @@",
        ">>> x",
        '"""',
        "'''",
        "#",
        "\\",
        "+++",
        "(",
        ")",
        "test(",
        "latest.py",
        "@Test",
        "[Test]",
        "TEST_F(",
        ";",
        "}",
        "{",
        "\n",
        "\r",
        "\x00",
        "\ud800",
    ]
)


@given(text=st.lists(_PATCH_TOKENS, max_size=48).map("".join))
@example(text="\x00")
@example(text="\ud800")
@example(text="@@ -1 +1 @@\r\n+def test_x():")
@example(text='"""')
@example(text="+")
def test_any_patch_text_is_answered_without_an_exception(text: str) -> None:
    result = split_diff([make_file("src/a.py", diff=text), make_file("tests/test_x.py")])

    if isinstance(result, Split):
        assert set(result.ambiguous) <= {"src/a.py"}


def test_a_line_of_a_million_characters_is_judged_quickly() -> None:
    huge = "x" * 1_000_000

    plain = split_diff([make_file("src/a.py", diff=f"@@ -1 +1 @@\n+{huge}\n")])
    test_at_the_end = split_diff(
        [make_file("src/a.py", diff=f"@@ -1 +1 @@\n+{huge}\n+def test_x():\n")]
    )

    assert isinstance(plain, Split) and plain.ambiguous == ()
    assert isinstance(test_at_the_end, Split) and test_at_the_end.ambiguous == ("src/a.py",)


def test_a_line_dense_with_string_markers_is_judged_quickly() -> None:
    # A line of alternating triple-quote markers is read in one pass, not one pass per
    # marker (measured on this machine, 19 Dec 2026: reading it marker by marker took
    # 2.0 s for this line).
    dense = ('"""' + "'''") * 166_667
    started = time.perf_counter()
    result = split_diff([make_file("src/a.py", diff=f"@@ -1 +1 @@\n+{dense}\n")])
    taken = time.perf_counter() - started

    assert isinstance(result, Split) and result.ambiguous == ()
    assert taken < 1.0, f"a marker-dense line of {len(dense)} characters took {taken:.3f}s"
