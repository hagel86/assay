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
        self._index = 0
        self.calls: list[tuple[str, TrialContext]] = []

    def invocation(self, ctx: TrialContext) -> Invocation:
        self.calls.append(("invocation", ctx))
        if self._index >= len(self._script):
            raise AssertionError(f"unscripted FakeAdapter.invocation call #{self._index + 1}")
        # Asked for as often as a trial needs: the sandbox's own variables exist only
        # once it has been created, so a trial renders its command again after that. What
        # a step answers does not change until its report is asked for.
        return self._script[self._index].invocation

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        _ = result
        self.calls.append(("report", ctx))
        if self._index >= len(self._script):
            raise AssertionError(f"unscripted FakeAdapter.report call #{self._index + 1}")
        step = self._script[self._index]
        self._index += 1
        return step.report
