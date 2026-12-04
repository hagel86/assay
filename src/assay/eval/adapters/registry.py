"""Adapter registry with entry-point discovery (EV5)."""

from __future__ import annotations

from importlib.metadata import entry_points

from assay.config.errors import ConfigError
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.adapters.cli_adapter import CliAdapter
from assay.eval.types import HarnessSpec

_REGISTRY: dict[str, type[HarnessAdapter]] = {CliAdapter.kind: CliAdapter}


def register(adapter_cls: type[HarnessAdapter]) -> None:
    """Register an adapter class by its ``kind`` name."""
    _REGISTRY[adapter_cls.kind] = adapter_cls


def _discover_entry_points() -> dict[str, type[HarnessAdapter]]:
    found: dict[str, type[HarnessAdapter]] = {}
    for ep in entry_points(group="assay.harnesses"):
        loaded = ep.load()
        if isinstance(loaded, type) and issubclass(loaded, HarnessAdapter):
            found[ep.name] = loaded
    return found


def adapter_for(spec: HarnessSpec) -> HarnessAdapter:
    """Instantiate the adapter configured by ``spec.adapter`` or raise ConfigError."""
    cls = _REGISTRY.get(spec.adapter)
    if cls is None:
        cls = _discover_entry_points().get(spec.adapter)
    if cls is None:
        raise ConfigError([f"harnesses.{spec.name}.adapter: unknown adapter {spec.adapter!r}"])
    return cls(spec)
