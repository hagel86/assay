"""Git operations on a repository checkout (COLLECTOR 5.2).

Each function shells out to the ``git`` CLI over ``subprocess.run`` with an argv list (never a
shell), an environment that disables terminal prompts, captured utf-8 output, and ``check=False``
so the exit code is inspected here. A failed command raises :class:`GitError` carrying the
subcommand, the exit code and git's stderr; :func:`apply_check` reports failure as a return
value instead.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

_SHA = re.compile(r"[0-9a-fA-F]{4,64}")
_TIMEOUT_SECONDS = 600.0  # not applied yet


class GitError(Exception):
    """A git command failed."""

    def __init__(self, message: str, returncode: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def _run(
    args: Sequence[str], *, stdin: str | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` with ``args`` (the words after the leading ``git``) and capture its output."""
    if env is None:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", *args], input=stdin, env=env, capture_output=True, encoding="utf-8", check=False
    )


def _subcommand(args: Sequence[str]) -> str:
    """The subcommand in ``args``, skipping options and the repository path after ``-C``."""
    words = iter(args)
    for word in words:
        if word == "-C":
            next(words, None)
        elif not word.startswith("-"):
            return word
    return "git"


def _must(
    args: Sequence[str], *, stdin: str | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` and raise :class:`GitError` if it exits non-zero."""
    done = _run(args, stdin=stdin, env=env)
    if done.returncode != 0:
        stderr = (done.stderr or "").strip()
        raise GitError(
            f"git {_subcommand(args)} failed (exit {done.returncode}): {stderr}",
            done.returncode,
            stderr,
        )
    return done


def clone(url: str, dest: Path) -> None:
    """Clone ``url`` into ``dest`` with its full history; refuse URLs that embed credentials."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            f"refusing to clone from {parts.hostname or 'a URL'}:"
            " a URL with credentials is not accepted; credentials are injected separately"
        )
    _must(["clone", "--quiet", "--", url, str(dest)])


def checkout(repo: Path, sha: str) -> None:
    """Detach ``repo``'s HEAD at the commit ``sha``, rejecting anything that is not a SHA."""
    if not _SHA.fullmatch(sha):
        raise ValueError(f"{sha!r} is not a commit SHA: expected 4 to 64 hexadecimal characters")
    _must(["-C", str(repo), "checkout", "--quiet", "--detach", sha])


def apply_check(repo: Path, patch: str) -> tuple[bool, str]:
    """Could ``patch`` be applied to ``repo``? ``(False, git's stderr)`` when it could not."""
    done = _run(["-C", str(repo), "apply", "--check", "-"], stdin=patch)
    if done.returncode != 0:
        return False, (done.stderr or "").strip()
    return True, ""


def apply(repo: Path, patch: str) -> None:
    """Apply ``patch`` to ``repo``'s work tree without staging or committing anything."""
    _must(["-C", str(repo), "apply", "-"], stdin=patch)


def export_tree(repo: Path, dest: Path) -> None:
    """Write the tree committed at ``repo``'s HEAD into ``dest``, without ``.git``.

    The export honours no ``export-ignore`` attribute (unlike ``git archive``) and uses a
    throw-away index outside the repository, so untracked files, uncommitted changes, and the
    repository's own index and work tree are left exactly as they are.
    """
    if dest.is_dir() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty; refusing to export a tree into it")
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_INDEX_FILE": f"{tmp}/index"}
        _must(["-C", str(repo), "read-tree", "HEAD"], env=env)
        _must(["-C", str(repo), "checkout-index", "--all", f"--prefix={dest.resolve()}/"], env=env)


def tree_mismatch(repo: Path, commit: str) -> str:
    """How ``repo``'s work tree differs from ``commit``'s tree, or ``""`` when it does not.

    The work-tree tree is built in a throw-away index outside the repository with ``git add
    --all --force`` (tracked, untracked and gitignored files alike, never ``.git``), so the
    repository's own index and work tree are left exactly as they are. A mismatch is the raw
    ``git diff-tree`` output: one line per differing path, each ending ``\\t<path>``.
    """
    if not _SHA.fullmatch(commit):
        raise ValueError(f"{commit!r} is not a commit SHA: expected 4 to 64 hexadecimal characters")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_INDEX_FILE": f"{tmp}/index"}
        _must(["-C", str(repo), "add", "--all", "--force", "."], env=env)
        work_tree = _must(["-C", str(repo), "write-tree"], env=env).stdout.strip()
    return _must(
        ["-C", str(repo), "diff-tree", "-r", "--no-renames", work_tree, f"{commit}^{{tree}}"]
    ).stdout
