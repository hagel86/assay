"""JSON form of the core types (stub: the API exists, with no behavior yet)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def to_json_dict(obj: Any) -> dict[str, Any]:
    """Encode a dataclass instance as a JSON-ready dict."""
    return {}


def from_json_dict(cls: type[Any], data: Mapping[str, Any]) -> Any:
    """Decode a dict produced by :func:`to_json_dict` back into ``cls``."""
    return None
