"""Unpacking what a sandbox hands back, through the safe filter (spec 5.2).

A backend that copies a tree out as an archive unpacks it here and nowhere else. Nothing
from the sandbox is run to do it, and only files and directories are ever made.
"""

from __future__ import annotations

import io
import shutil
import tarfile
from pathlib import Path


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
    if not (member.isdir() or member.isfile()):
        return f"{member.name!r} is neither a file nor a directory"
    return None


def unpack(stream: bytes, dest: Path) -> int:
    """Unpack a tar stream copied out of a sandbox into ``dest``. Returns the files written.

    The whole archive is refused, and nothing written, if one member has an absolute path or
    ``..`` in it, or is a link, a device node or a fifo. Only files and directories are ever
    made, each at a path checked to stay under ``dest``, and this interpreter makes them:
    nothing is run from the sandbox's tree.
    """
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as tar:
        members = tar.getmembers()
        for member in members:
            why = _refused(member)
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
