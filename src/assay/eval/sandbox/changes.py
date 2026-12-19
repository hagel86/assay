"""What a setup command changed in a trial's work tree.

A backend describes the work tree before the command runs and once it has ended: on the
host, where the backend mounts the tree (:func:`describe`), or from a listing the sandbox
writes of it (:func:`read_listing`). Either way the tree is a mapping of each path under its
root to what it is: a file by whether its owner may run it, its size and a digest of what it
holds; a link by where it points; a directory, and any other entry, by being one.
:func:`changed` names every path the two descriptions do not agree on, and :func:`roots` keeps
the outermost of them, a path with no ancestor among them: what a trial leaves out, it leaves
out by roots — and puts the base back by them (:func:`as_before`).

By path, and by nothing else. The patch made once the base is back is the agent's alone as far
as those paths go: what the agent changed under one of them is not in the patch, as the base's
version of it is, and a file the command made that the agent copied or moved elsewhere is in
the patch under its new name. A setup command is then to change no path the agent has work
under.

A file is known to a listing by the checksum and the size `cksum` writes of it, a CRC and a
length: two files may share them by chance, and a command that would make two on purpose is
none of a trial's, which runs the command the eval names.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import NoReturn

from assay.eval.sandbox.base import SandboxError

# The one directory the patch's vetting leaves alone: the top level's, and none below it.
_TOP_GIT = ".git"
# The bit git reads of a file's mode, as the patch is made: 100755 where it is set, 100644 where
# it is not, whoever else's execution bit is set.
_OWNER_RUNS = 0o100

# A file as `cksum` writes it: its CRC, its size and its name.
_CHECKSUM = re.compile(r"([0-9]+) ([0-9]+) (.+)")
# A link's target as the listing writes it: the target's bytes in hex and then the line break
# `readlink` ends it with — whole bytes, one at least before it — so that a tab, a line break or
# any other character in the target breaks no line.
_TARGET = re.compile(r"[0-9a-f]{2}(?:[0-9a-f][0-9a-f])*0a")


def describe(root: Path) -> dict[str, str]:
    """The tree at ``root``, each of its files, links and other entries by its path from the
    root, and each of its directories by a ``d``: a directory made is a change, and what was
    made under it is left out by it. A link is not followed. What cannot be read is described
    as that, ``u``: a file, and a directory, whose content is not gone into."""
    found: dict[str, str] = {}
    stack: list[tuple[Path, bool]] = [(root, True)]
    while stack:
        current, top = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            if top:
                raise SandboxError("cannot read the work tree") from None
            found[_under(current, root)] = "u"
            continue
        for entry in entries:
            if top and entry.name == _TOP_GIT:
                continue
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    found[_under(path, root)] = "l" + os.readlink(entry.path)
                elif entry.is_dir():
                    found[_under(path, root)] = "d"
                    stack.append((path, False))
                elif entry.is_file():
                    held = entry.stat()
                    found[_under(path, root)] = _file(path, held.st_mode)
                else:
                    found[_under(path, root)] = "o"
            except OSError:
                found[_under(path, root)] = "u"
    return found


def _under(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _file(path: Path, mode: int) -> str:
    try:
        with path.open("rb") as held:
            size = os.fstat(held.fileno()).st_size
            digest = hashlib.file_digest(held, "sha256").hexdigest()
            return f"f{'+' if mode & _OWNER_RUNS else '-'}{size}:{digest}"
    except OSError:
        return "u"


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> tuple[str, ...]:
    """Every path the two descriptions of a tree do not agree on — in one alone, or another
    thing in each — in order of its path."""
    return tuple(
        sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    )


def roots(paths: Iterable[str]) -> tuple[str, ...]:
    """The outermost of ``paths``: each with no ancestor among them, in order of its path."""
    given = set(paths)
    return tuple(
        sorted(path for path in given if not any(parent in given for parent in _ancestors(path)))
    )


def _ancestors(path: str) -> Iterator[str]:
    parts = path.split("/")
    for at in range(1, len(parts)):
        yield "/".join(parts[:at])


def read_listing(text: str) -> dict[str, str]:
    """The tree a sandbox listed in ``text``, as :func:`describe` would hold it: what ``cksum``
    wrote of each file, a line to itself for each file its owner may run, for each directory,
    and one line for each link — its target in hex — and each other entry. A line in none of
    these forms, a path that would leave the tree, or one naming a path the listing does not,
    refuses the whole of it: half a listing would read as a tree of fewer files, and a path
    beyond the tree is nowhere a trial may leave out or put back."""
    found: dict[str, str] = {}
    running: set[str] = set()
    for line in text.split("\n"):
        if not line:
            continue
        kind, _, rest = line.partition(" ")
        if kind == "l":
            target, tab, path = rest.partition("\t")
            if not tab or _TARGET.fullmatch(target) is None or "\t" in path:
                _refused()
            _note(found, _listed(path), "l" + os.fsdecode(bytes.fromhex(target)[:-1]))
        elif kind == "o":
            _note(found, _listed(rest), "o")
        elif kind == "x":
            running.add(_listed(rest))
        elif kind == "d":
            _note(found, _listed(rest), "d")
        else:
            summed = _CHECKSUM.fullmatch(line)
            if summed is None:
                _refused()
            crc, size, path = summed.groups()
            _note(found, _listed(path), f"f-{size}:{crc}")
    for path in running:
        # A file the listing named, and once: what is not a file's line is no line to say so of.
        if not found.get(path, "").startswith("f-"):
            _refused()
        found[path] = "f+" + found[path][2:]
    return found


def _note(found: dict[str, str], path: str, said: str) -> None:
    """What one line says of ``path``: the first line to, and a second is refused, whatever it
    says. A path is one thing in a tree, and the line that says its owner may run it is no
    second word on it: it is read once every line is."""
    if path in found:
        _refused()
    found[path] = said


def _listed(path: str) -> str:
    """A path as the listing names it, from the work tree: without the ``./`` it starts with.
    The listing is the sandbox's to write, so the path is taken only as one under the tree
    (:func:`_under_the_root`). What a trial then leaves out or puts back stays under the tree."""
    if not path.startswith("./") or not _under_the_root(path[2:]):
        _refused()
    return path[2:]


def _under_the_root(path: str) -> bool:
    """Whether ``path``, as named from a tree's root, is a path under that root as the patch
    reads names: every part of it is named, and none is a dot or a doubled one — so it is not
    the root, above it or absolute — and it holds no line break, no return and no null."""
    if any(part in ("", ".", "..") for part in path.split("/")):
        return False
    return not any(one in path for one in "\n\r\x00")


def _refused() -> NoReturn:
    raise SandboxError("cannot read the listing of the work tree")


def as_before(base: Path, tree: Path, moved: Iterable[str]) -> None:
    """Put ``tree`` under each path of ``moved`` as ``base`` holds it: what the base has is
    copied back over what is there, its links and its modes alike, and what the base never had
    is taken away, with all that is under it. A path that is nowhere is passed over.

    What a setup command left in a trial's copy of the tree is then nowhere in the copy, and
    the patch made of the copy against the base — as it is always made, naming no path — shows
    the base's version of each of those paths and the agent's work elsewhere.

    The paths are the sandbox's to say, so each is read before anything is taken away under
    it. One that is not a path under the tree (:func:`_under_the_root`) is refused, and so is
    one above which a link stands in the tree: what would be taken away and put back under it
    is then elsewhere than in the tree. What cannot be taken away or put back for an error of
    the file system is refused as the sandbox's own, with the path named. A path that is
    nowhere in the tree and nowhere in the base is passed over, and so is one above which
    something that is no directory stands in the tree: the agent put a file where a directory
    was, and the base's path is nowhere under it. The paths before one that is refused have
    been put back already.
    """
    for path in moved:
        if not _under_the_root(path):
            raise SandboxError(
                f"cannot put the base back under {path!r}: not a path under the tree"
            )
        now = _reached(tree, path)
        if now is None:
            continue
        try:
            _take_away(now)
            _put_back(base / path, now)
        except OSError as error:
            raise SandboxError(f"cannot put the base back under {path}: {error}") from None


def under_a_link(tree: Path, path: str) -> bool:
    """Whether a link stands in ``tree`` above ``path``, named from the tree's root: in one of
    the directories that reach it, and not at the path itself. The tree is not read for links
    until the patch is made of it, and under a link lies what is no part of the tree."""
    reached = tree
    for part in path.split("/")[:-1]:
        reached = reached / part
        if reached.is_symlink():
            return True
    return False


def _reached(tree: Path, path: str) -> Path | None:
    """Where ``path`` is in ``tree``, reached through its directories alone. A link standing
    above the path in the tree refuses (:func:`under_a_link`). Where something that is no
    directory stands above it, None: nothing is under it in the tree to take away, and the
    base's path is nowhere to be put back to."""
    if under_a_link(tree, path):
        raise SandboxError(
            f"cannot put the base back under {path}: a link stands above it in the tree"
        )
    reached = tree
    for part in path.split("/")[:-1]:
        reached = reached / part
        if not reached.is_dir() and os.path.lexists(reached):
            return None
    return tree / path


def _take_away(path: Path) -> None:
    """What stands at ``path`` — a link, a file, a fifo or a socket, or a directory with all
    under it; nothing where nothing does."""
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def _put_back(was: Path, now: Path) -> None:
    """What the base holds at ``was`` put at ``now``, as it is, under its directory made again
    where the tree has it no longer; nothing where the base holds nothing there."""
    if not (was.is_symlink() or was.is_dir() or was.is_file()):
        return
    now.parent.mkdir(parents=True, exist_ok=True)
    if was.is_symlink():
        os.symlink(os.readlink(was), now)
    elif was.is_dir():
        shutil.copytree(was, now, symlinks=True)
    else:
        shutil.copy2(was, now)
