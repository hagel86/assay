"""The limits ``environment.resources`` gives a source's test containers."""

from __future__ import annotations

from typing import Any


def limits_of(resources: Any) -> Any:
    raise NotImplementedError


def with_limits(runner: Any, source: Any) -> Any:
    raise NotImplementedError
