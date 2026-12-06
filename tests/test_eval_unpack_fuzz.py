"""The unpacker of a sandbox's tree, fuzzed (item 7 of the testing-methods brief).

What a sandbox hands back as its tree is an archive, and the sandbox is the agent's: the
archive is read here as an enemy would write it. Hypothesis draws the members (their names,
their kinds, their modes and their order), and a law written in this file, apart from the
unpacker's code, says what must become of them:

- an archive with a member that does not stay inside the tree, or that is a link or a
  special file, or with a path that is both a file and a directory, or that is a file twice,
  is **refused whole, and nothing is written**;
- any other archive is unpacked, and what is on the disk afterwards is its files, each
  holding what it held, and directories: nothing else.

And always, refused or not: nothing is written beside the destination.

A file can also come as GNU tar writes one with holes: long, with most of its length not in
the archive at all. Such a member is refused too: what would be written is not what the
archive holds, and a small archive could fill the disk.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay.eval.sandbox.unpack import UnpackRefused, unpack


class _Member(NamedTuple):
    kind: str
    name: str
    data: bytes
    mode: int


_PIECE = st.one_of(
    st.sampled_from([".", "..", "a", "b", "work"]), st.text(alphabet="abc. ", max_size=2)
)
# A member's name: a few pieces about slashes, with a lead and a tail, a tree's path or not.
_NAME = st.builds(
    lambda lead, parts, tail: lead + "/".join(parts) + tail,
    st.sampled_from(["", "/", "./"]),
    st.lists(_PIECE, min_size=1, max_size=3),
    st.sampled_from(["", "/", "//"]),
)
_MEMBER = st.builds(
    _Member,
    st.sampled_from(["file", "dir", "symlink", "hardlink", "fifo", "chardev"]),
    _NAME,
    st.binary(max_size=16),
    st.sampled_from([0o644, 0o755, 0o000, 0o500, 0o4755]),
)
_MEMBERS = st.lists(_MEMBER, max_size=4)

_SPECIAL = {
    "symlink": tarfile.SYMTYPE,
    "hardlink": tarfile.LNKTYPE,
    "fifo": tarfile.FIFOTYPE,
    "chardev": tarfile.CHRTYPE,
}


def _as_read(member: _Member) -> str:
    """The name the archive is read back with: a directory's loses its trailing slashes."""
    return member.name.rstrip("/") if member.kind == "dir" else member.name


def _archive(members: list[_Member]) -> bytes:
    """The archive as a tar program would write these members, in this order."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for member in members:
            info = tarfile.TarInfo(_as_read(member))
            info.mode = member.mode
            if member.kind in _SPECIAL:
                info.type = _SPECIAL[member.kind]
                info.linkname = member.data.decode("latin-1")
            elif member.kind == "dir":
                info.type = tarfile.DIRTYPE
            else:
                info.size = len(member.data)
            held = io.BytesIO(member.data) if member.kind == "file" else None
            tar.addfile(info, held)
    return out.getvalue()


def _law(members: list[_Member]) -> tuple[str, list[tuple[tuple[str, ...], bytes]]]:
    """What must become of the archive: ``("refused", [])``, or ``("unpacked", files)``, the
    files as the path each lands at and what it holds."""
    files: dict[tuple[str, ...], bytes] = {}
    directories: set[tuple[str, ...]] = set()
    for member in members:
        name = _as_read(member)
        path = PurePosixPath(name).parts
        # A file at the destination itself is not under it.
        if name.startswith("/") or ".." in path or (path == () and member.kind == "file"):
            return "refused", []
        if member.kind not in ("file", "dir"):
            return "refused", []
        directories.update(path[:at] for at in range(1, len(path)))
        if member.kind == "dir":
            directories.add(path)
        elif path in files:
            # No tree has one path twice.
            return "refused", []
        else:
            files[path] = member.data
    # No tree has one path both a file and a directory.
    if any(path in directories for path in files):
        return "refused", []
    return "unpacked", sorted(files.items())


def _landed(root: Path) -> list[tuple[tuple[str, ...], bytes]]:
    """The files under ``root``: each one's path from the root and what it holds. A file the
    archive gave no read bit is given one here, to be read: the mode is not what is checked."""
    found = []
    for path in sorted(root.rglob("*")):
        assert path.is_file() or path.is_dir(), f"{path} is neither a file nor a directory"
        if path.is_file():
            path.chmod(0o600)
            found.append((path.relative_to(root).parts, path.read_bytes()))
    return sorted(found)


@settings(max_examples=300, deadline=None)
# One path both a file and a directory, the ways it can come. The unpacker wrote the first
# of them and then failed, before this file was written.
@example(members=[_Member("file", "a", b"A", 0o644), _Member("file", "a/b", b"B", 0o644)])
@example(members=[_Member("dir", "a", b"", 0o755), _Member("file", "a", b"A", 0o644)])
@example(members=[_Member("file", "a", b"A", 0o644), _Member("dir", "a", b"", 0o755)])
@example(members=[_Member("file", "a/b", b"B", 0o644), _Member("file", "a", b"A", 0o644)])
# A file at the destination itself: refused, with the file before it written all the same.
@example(members=[_Member("file", "a", b"", 0o644), _Member("file", ".", b"", 0o644)])
# One file twice, the first without a write bit: the second could not be written over it.
@example(members=[_Member("file", "a", b"", 0o000), _Member("file", "a", b"A", 0o644)])
# What was refused before this file was written, each once, and the last file written first.
@example(members=[_Member("file", "a", b"A", 0o644), _Member("file", "../x", b"X", 0o644)])
@example(members=[_Member("file", "a/b", b"B", 0o644), _Member("symlink", "a", b"/etc", 0o644)])
@example(members=[_Member("hardlink", "a", b"b", 0o644)])
@example(members=[_Member("fifo", "a", b"", 0o644)])
@example(members=[_Member("chardev", "a", b"", 0o644)])
@given(members=_MEMBERS)
def test_an_archive_is_refused_whole_or_unpacked_as_files_and_directories(
    tmp_path_factory: pytest.TempdirFactory, members: list[_Member]
) -> None:
    where = tmp_path_factory.mktemp("unpack")
    dest = where / "tree"
    dest.mkdir()
    (where / "beside").write_text("as it was")
    verdict, files = _law(members)
    try:
        written = unpack(_archive(members), dest)
    except UnpackRefused:
        assert verdict == "refused", members
        assert _landed(dest) == [], members
    else:
        assert verdict == "unpacked", (members, written)
        assert written == sum(1 for member in members if member.kind == "file"), (members, written)
        assert _landed(dest) == files, members
    assert (where / "beside").read_text() == "as it was"
    assert sorted(path.name for path in where.iterdir()) == ["beside", "tree"]


# --- A file with holes, as GNU tar writes one ---


def _sparse(name: str, size: int, data: bytes) -> bytes:
    """One member as GNU tar writes a file with holes (the format tar 1.35 writes by default):
    ``size`` bytes long, of which the archive holds ``data``, at its start. The rest of it is
    not in the archive at all."""
    info = tarfile.TarInfo(name)
    info.type = tarfile.GNUTYPE_SPARSE
    info.size = len(data)
    header = bytearray(info.tobuf(format=tarfile.GNU_FORMAT))
    for at, value in ((386, 0), (398, len(data)), (410, size), (422, 0), (483, size)):
        header[at : at + 12] = b"%011o\0" % value
    header[148:156] = b"        "
    header[148:156] = b"%06o\0 " % sum(header)
    return bytes(header) + data + b"\0" * (-len(data) % 512)


@settings(max_examples=50, deadline=None)
# As GNU tar wrote it in a container: an archive of 10,240 bytes, for a file of 8 MiB.
@example(name="big.bin", size=8 * 1024 * 1024, data=b"hello")
@given(
    name=st.from_regex(r"[a-z]{1,8}\.(bin|dat)", fullmatch=True),
    size=st.integers(0, 4_000_000),
    data=st.binary(max_size=32),
)
def test_a_file_with_holes_is_refused_rather_than_written_out_to_its_length(
    tmp_path_factory: pytest.TempdirFactory, name: str, size: int, data: bytes
) -> None:
    where = tmp_path_factory.mktemp("sparse")
    dest = where / "tree"
    dest.mkdir()
    with pytest.raises(UnpackRefused, match="sparse"):
        unpack(_sparse(name, size, data) + b"\0" * 1024, dest)
    assert list(dest.iterdir()) == []
