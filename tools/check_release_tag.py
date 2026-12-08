"""Check that a release tag matches ``v`` + the version in ``pyproject.toml``."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

DEFAULT_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def read_project_version(pyproject_path: Path = DEFAULT_PYPROJECT) -> str:
    """Return ``[project].version`` from *pyproject_path*."""
    return ""


def check_tag(tag: str, version: str) -> str | None:
    """Return ``None`` when *tag* equals ``f'v{version}'``, else an error message."""
    return "unimplemented"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: exit 0 on match, 1 with a diagnostic on mismatch."""
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
