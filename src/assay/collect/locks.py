"""The dependency lock digest of a tree (COLLECTOR 5.4, reuse before rebuild).

``lock_digest`` answers what a cached image was installed for: the SHA-256 over the
sorted (relative path, content digest) of the lock files a tree holds — ``""`` when it
holds none. The files are named by a list of spellings only: no package manager is run
or parsed, and a source may name further globs with ``environment.lockfiles``, read the
way ``test_paths`` globs are (:func:`assay.collect.paths.glob_match`).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

__all__ = ["DEFAULT_LOCKFILES", "lock_digest"]

# One lockfile spelling per entry, as a whole-path glob: the names the recipe lint puts
# in evidence for npm, Maven, Gradle and .NET, the locks of the managers it judges by
# flag (Cargo) and by tree (Go), and the common spellings of the rest. Spelling, not
# logic: a name here is never parsed and no manager is ever run.
DEFAULT_LOCKFILES: tuple[str, ...] = (
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/Cargo.lock",
    "**/lockfile.json",
    "**/gradle.lockfile",
    "**/packages.lock.json",
    "**/go.mod",
    "**/go.sum",
    "**/poetry.lock",
    "**/uv.lock",
    "**/Pipfile.lock",
    "**/requirements.lock",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/Gemfile.lock",
    "**/composer.lock",
    "**/mix.lock",
    "**/Package.resolved",
    "**/pubspec.lock",
)


def lock_digest(tree: Path, *, extra: Sequence[str] = ()) -> str:
    """The lock digest of the tree at ``tree``: the SHA-256 over the sorted (relative
    path, content digest) of the lock files it holds, each field length-prefixed so
    borders cannot blur; ``""`` when it holds none. ``extra`` names further whole-path
    globs, as ``environment.lockfiles`` does. A symlink is never followed."""
    raise NotImplementedError("lock_digest")
