"""Git operations on a repository checkout (COLLECTOR 5.2). Stub: not implemented yet."""

from __future__ import annotations

from pathlib import Path


class GitError(Exception):
    """A git command failed."""

    def __init__(self, message: str, returncode: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def clone(url: str, dest: Path) -> None:
    return None


def checkout(repo: Path, sha: str) -> None:
    return None


def apply_check(repo: Path, patch: str) -> tuple[bool, str]:
    return True, ""


def apply(repo: Path, patch: str) -> None:
    return None


def export_tree(repo: Path, dest: Path) -> None:
    return None
