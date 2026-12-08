"""Unpacking what a sandbox hands back, through the safe filter (spec 5.2).

A backend that copies a tree out as an archive unpacks it here and nowhere else. Nothing
from the sandbox is run to do it, and only files and directories are ever made.
"""

from __future__ import annotations

import io
import shutil
import tarfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath


class UnpackRefused(ValueError):
    """An archive from a sandbox that the safe filter will not unpack."""


def _refused(member: tarfile.TarInfo) -> str | None:
    """Why ``member`` is not unpacked, or None when it is an ordinary file or directory."""
    if member.name.startswith("/") or ".." in Path(member.name).parts:
        return f"{member.name!r} does not stay inside the sandbox's tree"
    if member.issym() or member.islnk():
        return f"{member.name!r} is a link"
    if member.isdev() or member.isfifo():
        return f"{member.name!r} is a special file"
    if member.sparse is not None:
        # Written out to its length, most of it would be hole: not what the archive holds.
        return f"{member.name!r} is a sparse file"
    if not (member.isdir() or member.isfile()):
        return f"{member.name!r} is neither a file nor a directory"
    return None


def _no_tree_for(members: Sequence[tarfile.TarInfo]) -> str | None:
    """Why no tree is shaped like ``members``, or None when one is: a file where the tree's
    root is or where one of its directories is, or a file the tree has twice."""
    files: dict[tuple[str, ...], str] = {}
    directories: set[tuple[str, ...]] = set()
    for member in members:
        path = PurePosixPath(member.name).parts
        directories.update(path[:at] for at in range(1, len(path)))
        if member.isdir():
            directories.add(path)
            continue
        if path in files:
            return f"{member.name!r} is in the archive twice"
        files[path] = member.name
    if () in files:
        return f"{files[()]!r} is the destination itself, not under it"
    for path, name in files.items():
        if path in directories:
            return f"{name!r} is a file where the tree has a directory"
    return None


def unpack(stream: bytes, dest: Path) -> int:
    """Unpack a tar stream copied out of a sandbox into ``dest``. Returns the files written.

    The whole archive is refused, and nothing written, if one member has an absolute path or
    ``..`` in it, is a link, a device node, a fifo or a file with holes, or is a file where the
    tree would have its root or a directory, or is a file the archive has twice. Only files
    and directories are ever made, each at a path checked to stay under ``dest``, and this
    interpreter makes them: nothing is run from the sandbox's tree.
    """
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as tar:
        members = tar.getmembers()
        for member in members:
            why = _refused(member)
            if why is not None:
                raise UnpackRefused(why)
        why = _no_tree_for(members)
        if why is not None:
            raise UnpackRefused(why)
        root = dest.resolve()
        written = 0
        for member in members:
            target = (root / member.name).resolve()
            if not target.is_relative_to(root) or (target == root and not member.isdir()):
                raise UnpackRefused(f"{member.name!r} leaves the destination")
            if member.isdir():
                if target != root:
                    target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            assert source is not None
            with source, open(target, "wb") as out:
                shutil.copyfileobj(source, out)
            target.chmod(member.mode & 0o777)
            written += 1
    return written
