"""An arm's tools: the MCP servers, the hooks and the extra arguments its config names."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from assay.eval.adapters.base import HarnessAdapter
from assay.eval.types import ArmSpec


def unsupported(adapters: Mapping[str, HarnessAdapter], arms: Sequence[ArmSpec]) -> str | None:
    """STUB: no run is refused."""
    _ = adapters, arms
    return None
