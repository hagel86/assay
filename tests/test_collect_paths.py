"""Path matching for the metadata gate (COLLECTOR 5.1)."""

from __future__ import annotations

import pytest

from assay.collect.paths import glob_match, is_test_path


@pytest.mark.parametrize(
    "path",
    [
        "tests/a.py",
        "pkg/test_x.py",
        "e2e/x.js",
        "testing/y.py",
        "x_test.go",
        "test/a.py",
        "src/pkg/tests/deep/b.py",
        "pkg/sub/foo_test.py",
        "test_x.py",
    ],
)
def test_the_default_matcher_recognises_test_paths(path: str) -> None:
    assert is_test_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "contest/a.py",
        "latest.py",
        "src/refunds.py",
        "testdata/x.json",
        "Tests/a.py",
        "pkg/attest.py",
        "pkg/testify.py",
    ],
)
def test_the_default_matcher_ignores_look_alikes(path: str) -> None:
    assert not is_test_path(path)


def test_a_configured_test_paths_list_replaces_the_default() -> None:
    patterns = ("spec/**", "**/*_spec.rb")

    assert is_test_path("spec/a.rb", patterns)
    assert is_test_path("lib/deep/x_spec.rb", patterns)
    assert not is_test_path("tests/a.py", patterns)
    assert not is_test_path("pkg/test_x.py", patterns)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("a/*.py", "a/b.py", True),
        ("a/*.py", "a/b/c.py", False),
        ("a/**", "a/b/c.py", True),
        ("a/**", "a/b.py", True),
        ("a/**", "a", False),
        ("a/**", "ab/c.py", False),
        ("**/vendor/**", "vendor/x.go", True),
        ("**/vendor/**", "a/b/vendor/x.go", True),
        ("**/vendor/**", "avendor/x.go", False),
        ("**", "any/thing/at/all.txt", True),
        ("**/*.md", "README.md", True),
        ("**/*.md", "docs/a/b.md", True),
        ("a?c.py", "abc.py", True),
        ("a?c.py", "a/c.py", False),
        ("a.py", "abpy", False),
        ("a.py", "a.py", True),
        ("a(1)+.py", "a(1)+.py", True),
        ("src/*.py", "SRC/a.py", False),
        ("*.py", "a.py", True),
        ("*.py", "dir/a.py", False),
        ("src", "src/a.py", False),
        ("a/b", "a/bc", False),
    ],
)
def test_glob_match(pattern: str, path: str, expected: bool) -> None:
    assert glob_match(pattern, path) is expected
