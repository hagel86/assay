"""Path matching for the metadata gate (COLLECTOR 5.1). Stub: matches nothing."""

from __future__ import annotations

from collections.abc import Sequence


def glob_match(pattern: str, path: str) -> bool:
    return False


def is_test_path(path: str, test_paths: Sequence[str] = ()) -> bool:
    return False
