"""The dependency lock digest of a tree (COLLECTOR 5.4, reuse before rebuild).

``lock_digest`` answers what a cached image was installed for: the SHA-256 over the
sorted (relative path, content digest) of the lock files a tree holds — ``""`` when it
holds none. The files are named by a list of spellings only: no package manager is run
or parsed, and a source may name further globs with ``environment.lockfiles``, read the
way ``test_paths`` globs are (:func:`assay.collect.paths.glob_match`).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from pathlib import Path

from assay.collect.paths import glob_match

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
    patterns = (*DEFAULT_LOCKFILES, *extra)
    found: list[tuple[str, str]] = []
    for root, directories, files in os.walk(tree):
        here = Path(root)
        directories[:] = sorted(name for name in directories if not (here / name).is_symlink())
        for name in sorted(files):
            path = here / name
            if path.is_symlink():
                continue
            relative = path.relative_to(tree).as_posix()
            if not any(glob_match(pattern, relative) for pattern in patterns):
                continue
            try:
                found.append((relative, _content_ref(path)))
            except OSError:
                continue  # a lock file that has gone or cannot be read is no lock here
    if not found:
        return ""
    digest = hashlib.sha256()
    for relative, ref in sorted(found):
        for field in (relative, ref):
            data = field.encode()
            digest.update(len(data).to_bytes(8) + data)
    return "sha256:" + digest.hexdigest()


# How much of one lock file is held at once: a lock file can be any size, and the
# digest reads it in pieces, never whole.
_READ_BYTES = 1024 * 1024


def _content_ref(path: Path) -> str:
    """The ``sha256:`` of the file's bytes, read in bounded memory."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_READ_BYTES):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()
