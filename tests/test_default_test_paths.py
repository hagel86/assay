"""The test paths a source has when it names none, read by every side from one list.

The collector's split of a pull, the grader's reading of a patch and the dry run's answer take
the same list: the test directory and file names there always were, and the names JavaScript
and TypeScript give their tests. A source's own ``test_paths`` replaces it for each of them
alike, and the dry run says which a source has.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_collect_cli import source_entry, write_config
from test_collect_diffsplit import make_file

from assay.cli import main
from assay.collect.diffsplit import Split, split_diff
from assay.collect.paths import DEFAULT_TEST_PATHS, is_test_path
from assay.eval.grader import _filter_patch

HUNK = "@@ -1 +1 @@\n-a\n+b\n"


def _section(path: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{HUNK}"


@pytest.mark.parametrize(
    "path",
    [
        "src/widget.test.ts",
        "src/widget.spec.ts",
        "src/deep/widget.test.tsx",
        "widget.spec.tsx",
        "src/widget.test.js",
        "widget.spec.js",
        "src/widget.test.jsx",
        "widget.spec.jsx",
        "src/widget.test.mjs",
        "widget.test.cjs",
        "__tests__/widget.ts",
        "src/__tests__/deep/widget.ts",
    ],
)
def test_the_default_matcher_takes_the_names_javascript_and_typescript_give_their_tests(
    path: str,
) -> None:
    assert is_test_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/widget.test.ts.bak",
        "src/widgettests.ts",
        "src/widget_tests.ts",
        "src/mytest.tsx",
        "docs/.__tests__.ts",
    ],
)
def test_the_default_matcher_still_leaves_the_look_alikes_alone(path: str) -> None:
    assert not is_test_path(path)


def test_a_test_file_javascript_names_lands_in_the_test_patch_by_default() -> None:
    result = split_diff(
        [
            make_file("src/widget.ts"),
            make_file("src/widget.test.ts"),
            make_file("src/widget.spec.ts"),
        ]
    )

    assert isinstance(result, Split), result
    assert "src/widget.ts" not in result.test_patch
    assert _section("src/widget.test.ts") in result.test_patch
    assert _section("src/widget.spec.ts") in result.test_patch
    assert "src/widget.test.ts" not in result.gold_patch
    assert _section("src/widget.ts") in result.gold_patch


def test_a_configured_list_replaces_the_default_for_the_collector_and_the_grader_alike() -> None:
    patterns = ("spec/**",)
    patch = _section("src/widget.ts") + _section("src/widget.test.ts")

    # The grader, asked for none, drops the test file from an agent's patch; asked for the
    # list, it keeps it, since the list does not name it.
    kept, dropped_tests, _ = _filter_patch(patch, test_paths=(), protected_globs=())
    assert dropped_tests == ("src/widget.test.ts",), dropped_tests
    assert _section("src/widget.test.ts") not in kept
    kept, dropped_tests, _ = _filter_patch(patch, test_paths=patterns, protected_globs=())
    assert (dropped_tests, kept) == ((), patch)

    # The collector, asked for the same list, files the same file with the fix.
    result = split_diff([make_file("src/widget.ts"), make_file("src/widget.test.ts")], patterns)

    assert isinstance(result, Split), result
    assert result.test_patch == ""
    assert _section("src/widget.test.ts") in result.gold_patch


def test_a_dry_run_prints_the_test_paths_of_each_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a"), source_entry("b", "acme/b", test_paths=["spec/**"])],
    )

    assert main(["collect", "--config", str(config), "--dry-run"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert f"a: test_paths: {', '.join(DEFAULT_TEST_PATHS)}" in lines, lines
    assert "b: test_paths: spec/**" in lines, lines
