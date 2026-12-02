"""Path matching for the metadata gate (COLLECTOR 5.1)."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Sequence
from functools import cache

_TEST_SEGMENTS = frozenset(("test", "tests", "testing", "e2e"))


@cache
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile one whole-path glob. Everything unnamed below is literal."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):  # zero or more leading directories
            out.append("(?:[^/]+/)*")
            index += 3
        elif pattern.startswith("**", index):  # anything, separators included
            out.append(".*")
            index += 2
        elif pattern[index] == "*":  # anything within one path segment
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":  # one character within one path segment
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out))


def check_globs(patterns: Sequence[str]) -> None:
    return None


def glob_match(pattern: str, path: str) -> bool:
    """Whole-path glob on ``/``-separated paths, case-sensitive."""
    return _glob_regex(pattern).fullmatch(path) is not None


def is_test_path(path: str, test_paths: Sequence[str] = ()) -> bool:
    """Whether a changed file is a test change. A configured ``test_paths`` list replaces the
    default; the default keys off test directory names and test file name shapes."""
    if test_paths:
        return any(glob_match(pattern, path) for pattern in test_paths)
    segments = path.split("/")
    if any(segment in _TEST_SEGMENTS for segment in segments):
        return True
    filename = segments[-1]
    return fnmatch.fnmatchcase(filename, "test_*") or fnmatch.fnmatchcase(filename, "*_test.*")
