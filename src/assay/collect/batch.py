"""Several configs in one ``assay collect``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path


class NoConfigMatch(Exception):
    """A pattern that names no config file."""


def expand_configs(patterns: Sequence[str]) -> list[Path]:
    """Every config file the patterns name."""
    raise NotImplementedError


def collect_configs(
    paths: Sequence[Path], *, run: Callable[[Path], int], jobs: int | None = None
) -> int:
    """Collect every config and return the command's exit code."""
    raise NotImplementedError
