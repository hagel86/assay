"""Generic CLI harness adapter driven by HarnessSpec templates (EV5)."""

from __future__ import annotations

from typing import ClassVar

from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
)


class CliAdapter(HarnessAdapter):
    kind: ClassVar[str] = "cli"

    def invocation(self, ctx: TrialContext) -> Invocation:
        raise NotImplementedError

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        raise NotImplementedError
