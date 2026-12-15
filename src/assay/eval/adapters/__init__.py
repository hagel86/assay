"""Pure harness adapters and adapter registry (EV5)."""

from __future__ import annotations

from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    ReplayEvent,
    TrialContext,
    Usage,
    check_adapter_contract,
)
from assay.eval.adapters.claude_code import ClaudeCodeAdapter
from assay.eval.adapters.cli_adapter import CliAdapter
from assay.eval.adapters.registry import adapter_for, register

__all__ = [
    "AgentProcessResult",
    "AgentReport",
    "ClaudeCodeAdapter",
    "CliAdapter",
    "HarnessAdapter",
    "Invocation",
    "ReplayEvent",
    "TrialContext",
    "Usage",
    "adapter_for",
    "check_adapter_contract",
    "register",
]

# The adapters in this package are registered as it is imported, before any run asks for one.
register(ClaudeCodeAdapter)
