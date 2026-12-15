"""The Claude Code adapter (EV5's CLI adapter, over Claude Code's stream-json)."""

from __future__ import annotations

from typing import ClassVar

from assay.eval.adapters.cli_adapter import CliAdapter


class ClaudeCodeAdapter(CliAdapter):
    kind: ClassVar[str] = "claude_code"
