"""Parsers that turn a test run's log into a test-to-status map (COLLECTOR 5.5)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from assay.parsers.pytest_json import ParsedLog


class LogParser(Protocol):
    """Module contract for turning a test run's log into a :class:`ParsedLog`."""

    def count_reports(self, log: str) -> int: ...
    def parse(self, log: str) -> ParsedLog: ...
    def raw_report(self, log: str) -> Mapping[str, object] | None: ...


PARSERS: Mapping[str, LogParser] = {}


def parser_for(name: str) -> LogParser | None:
    """Return the registered parser for ``name``, or ``None`` if unknown."""
    _ = name
    return None


def known_parsers() -> tuple[str, ...]:
    """Return the names of all registered log parsers."""
    return ()
