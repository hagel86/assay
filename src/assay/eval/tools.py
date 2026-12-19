"""An arm's tools: the MCP servers, the hooks and the extra arguments the eval config names for
it, given to its harness by the harness's adapter. The config describes them as any harness
takes them, and the adapter translates: the core of assay names no harness's flag and no MCP
product. An adapter that knows no way to pass servers or hooks refuses them, and a run with
such an arm is refused before any trial."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from assay.eval.adapters.base import HarnessAdapter
from assay.eval.types import ArmSpec


def unsupported(adapters: Mapping[str, HarnessAdapter], arms: Sequence[ArmSpec]) -> str | None:
    """Why a run cannot give each of its arms its tools, or None where it can: the first arm
    that names an MCP server or a hook and whose harness's adapter has no way to give them,
    named with the arm and its harness. Arguments alone are every command's to give."""
    for arm in arms:
        if not arm.tools.named:
            continue
        adapter = adapters.get(arm.harness)
        if adapter is None:
            continue
        refused = adapter.refused_tools()
        if refused is not None:
            return f"arm {arm.id}: {refused} (harness {arm.harness})"
    return None
