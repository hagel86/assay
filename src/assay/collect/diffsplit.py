"""Split a pull's diff into a test patch and a gold patch (COLLECTOR 5.3). Stub."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from assay.sources.base import PatchFile


@dataclass(frozen=True)
class Split:
    test_patch: str
    gold_patch: str


@dataclass(frozen=True)
class Rejected:
    code: str


def split_diff(files: Sequence[PatchFile], test_paths: Sequence[str] = ()) -> Split | Rejected:
    return Rejected("stub")
