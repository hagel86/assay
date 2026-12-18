"""What a setup command changed in a trial's work tree."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path


def describe(root: Path) -> dict[str, str]:
    raise NotImplementedError


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> tuple[str, ...]:
    raise NotImplementedError


def roots(paths: object) -> tuple[str, ...]:
    raise NotImplementedError


def read_listing(text: str) -> dict[str, str]:
    raise NotImplementedError
