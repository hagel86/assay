"""The error type shared by parsing and secret resolution."""

from __future__ import annotations

from collections.abc import Sequence


class ConfigError(Exception):
    """Every problem found in a config; ``problems`` holds one path-led message each."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("invalid config:\n" + "\n".join(f"  - {p}" for p in self.problems))
