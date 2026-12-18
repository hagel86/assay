"""``environment.resources`` as a collector config writes it."""

from __future__ import annotations

from typing import Any


def cpu(value: Any, path: str, problems: Any) -> str | None:
    raise NotImplementedError


def memory(value: Any, path: str, problems: Any) -> str | None:
    raise NotImplementedError
