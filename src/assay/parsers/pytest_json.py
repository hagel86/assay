"""Parser for a pytest ``--json-report`` log (COLLECTOR 5.5). Stub: not implemented yet."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class TestStatus(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    NONE = "NONE"


class UnparseableLog(ValueError):
    """The log holds no readable report."""


@dataclass(frozen=True)
class ParsedLog:
    statuses: Mapping[str, TestStatus]
    collection_errors: tuple[str, ...]


def normalize_test_id(nodeid: str) -> str:
    return nodeid


def parse(log: str) -> ParsedLog:
    return ParsedLog({}, ())
