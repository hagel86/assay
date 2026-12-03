"""Adapter registry with entry-point discovery (EV5)."""

from __future__ import annotations

from assay.eval.adapters.base import HarnessAdapter
from assay.eval.types import HarnessSpec


def register(adapter_cls: type[HarnessAdapter]) -> None:
    raise NotImplementedError


def adapter_for(spec: HarnessSpec) -> HarnessAdapter:
    raise NotImplementedError
