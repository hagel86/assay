"""Host-side patch extraction and safety vetting (EV7)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Extracted:
    patch: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class Rejected:
    code: str
    detail: str


def extract_patch(
    base_tree: Path,
    final_tree: Path,
    *,
    allow_binary: bool = False,
    max_kb: int = 1024,
) -> Extracted | Rejected:
    raise NotImplementedError
