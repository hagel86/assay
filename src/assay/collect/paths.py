"""Path matching for the metadata gate (COLLECTOR 5.1): which changed files are tests."""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import cache

from assay.config.errors import ConfigError

# The test paths a source has when it names none (COLLECTOR 5.1): a file under a directory
# named for tests, or so named itself; a file named ``test_*`` or ``*_test.*``; and the names
# JavaScript and TypeScript give their tests, under a ``__tests__`` directory or by a
# ``.test`` or ``.spec`` suffix. One list, read by the collector's split of a pull, the
# grader's reading of a patch and the dry run's answer alike.
DEFAULT_TEST_PATHS: tuple[str, ...] = (
    "**/test",
    "**/test/**",
    "**/tests",
    "**/tests/**",
    "**/testing",
    "**/testing/**",
    "**/e2e",
    "**/e2e/**",
    "**/__tests__/**",
    "**/test_*",
    "**/*_test.*",
    "**/*.test.ts",
    "**/*.spec.ts",
    "**/*.test.tsx",
    "**/*.spec.tsx",
    "**/*.test.js",
    "**/*.spec.js",
    "**/*.test.jsx",
    "**/*.spec.jsx",
    "**/*.test.mjs",
    "**/*.test.cjs",
)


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
    """Refuse every glob that ends in ``/``. It can match no file (a path never ends in a
    slash), so as an include it would filter out every pull, silently."""
    problems = [
        f"glob {pattern!r} ends in '/' and can match no file; write {pattern + '**'!r} for "
        "everything under a directory"
        for pattern in patterns
        if pattern.endswith("/")
    ]
    if problems:
        raise ConfigError(problems)


def glob_match(pattern: str, path: str) -> bool:
    """Whole-path glob on ``/``-separated paths, case-sensitive."""
    check_globs([pattern])
    return _glob_regex(pattern).fullmatch(path) is not None


def resolve_test_paths(configured: Sequence[str]) -> tuple[str, ...]:
    """The test paths a source's ``test_paths`` mean: its own when it names any, else the
    default."""
    return tuple(configured) if configured else DEFAULT_TEST_PATHS


def is_test_path(path: str, test_paths: Sequence[str] = ()) -> bool:
    """Whether a changed file is a test change, by the globs :func:`resolve_test_paths`
    names. A configured ``test_paths`` list replaces the default."""
    return any(glob_match(pattern, path) for pattern in resolve_test_paths(test_paths))
