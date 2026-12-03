"""Scripted fake HarnessAdapter for unit tests (EV5)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
)
from assay.eval.types import HarnessSpec


@dataclass(frozen=True)
class FakeAdapterStep:
    invocation: Invocation
    report: AgentReport


class FakeAdapter(HarnessAdapter):
    __test__ = False
    kind: ClassVar[str] = "fake"

    def __init__(
        self,
        spec: HarnessSpec | None = None,
        *,
        script: Sequence[FakeAdapterStep] = (),
    ) -> None:
        super().__init__(spec or HarnessSpec(name="fake", adapter="fake"))
        self._script = list(script)
        self._inv_index = 0
        self._rep_index = 0
        self.calls: list[tuple[str, TrialContext]] = []

    def invocation(self, ctx: TrialContext) -> Invocation:
        raise NotImplementedError

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        raise NotImplementedError
