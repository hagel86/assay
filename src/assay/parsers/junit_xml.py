"""Parser for JUnit XML test reports inside a run's log. Stub: not implemented yet."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog

__all__ = [
    "DuplicateTestIds",
    "ParsedLog",
    "TestStatus",
    "UnparseableLog",
    "count_reports",
    "parse",
    "raw_report",
]

_SCAN_BUDGET = 1024 * 1024
_CHUNK_SIZE = 65_536


class DuplicateTestIds(UnparseableLog):
    """The log lists one or more test ids more than once."""

    def __init__(self, ids: Iterable[str]) -> None:
        self.ids: tuple[str, ...] = tuple(ids)
        super().__init__("")


def count_reports(log: str) -> int:
    return -1


def raw_report(log: str) -> Mapping[str, object] | None:
    return {}


def parse(log: str) -> ParsedLog:
    return ParsedLog({}, (), (), ())
