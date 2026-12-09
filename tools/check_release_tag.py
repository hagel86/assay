"""Check that a release tag matches ``v`` + the version in ``pyproject.toml``."""

from __future__ import annotations

import argparse
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

DEFAULT_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def read_project_version(pyproject_path: Path = DEFAULT_PYPROJECT) -> str:
    """Return ``[project].version`` from *pyproject_path*."""
    with pyproject_path.open("rb") as held:
        data = tomllib.load(held)
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"{pyproject_path}: missing [project] table")
    version = project.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"{pyproject_path}: missing or invalid [project].version")
    return version


def check_tag(tag: str, version: str) -> str | None:
    """Return ``None`` when *tag* equals ``f'v{version}'``, else an error message."""
    expected = f"v{version}"
    if tag == expected:
        return None
    return (
        f"release tag {tag!r} does not match pyproject.toml version {version!r} "
        f"(expected {expected!r})"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_release_tag",
        description="Verify that a release tag matches 'v' + [project].version in pyproject.toml.",
    )
    parser.add_argument("tag", help="the git tag name to check (e.g. v0.1.0)")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        help="path to pyproject.toml (default: repository root)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: exit 0 on match, 1 with a diagnostic on mismatch."""
    args = _build_parser().parse_args(argv)
    try:
        version = read_project_version(args.pyproject)
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    error = check_tag(args.tag, version)
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
