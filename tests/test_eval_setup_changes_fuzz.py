"""The listing of a work tree is the sandbox's to write, and a trial leaves paths out of its
copy of the tree and puts the base's versions back by the paths it reads from it. Whatever a
sandbox writes, the listing is read as paths under the tree or refused as a whole, and never
raises another way. For a tree of whatever names a file may have, what the listing says of it
and what the host says agree on every path, on what each holds and on whether its owner may
run it.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from test_eval_setup_changes import _same_kind

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.changes import describe, read_listing
from assay.eval.sandbox.openshell_inside import LIST

# What a file may be called and still be named on a line: anything but a slash, a line break,
# a return or a null — a lone dot and a doubled one name directories, and are refused as parts.
_NAME = st.text(
    alphabet=st.characters(codec="utf-8", exclude_characters="/\n\r\x00"),
    min_size=1,
    max_size=10,
)
_PATH = st.lists(_NAME, min_size=1, max_size=3).map("/".join)
_SAFELY_UNDER = re.compile(r"[^/\n\r\x00]+(?:/[^/\n\r\x00]+)*")
_ASKED = re.compile(r"f[+-][0-9]+:[0-9]+|l.+|o|d")


def _left_a_line(part: str) -> bool:
    """Whether ``part`` names a directory rather than a file: empty, a dot or a doubled one."""
    return part in ("", ".", "..")


def _a_part(name: str) -> bool:
    """Whether ``name`` may be one part of a file's path: a lone dot and a doubled one name
    directories, and one would stand for the tree itself or for what is outside it."""
    return name not in (".", "..")


def _listed_of(tree: Path) -> str:
    """What the backend's listing says of ``tree``, run as a sandbox runs it, from where the
    tree stands in place of the sandbox's ``/work``."""
    done = subprocess.run(
        ["sh", "-c", LIST.replace("where=/work\n", f"where={tree}\n"), "sh"],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@given(st.text(max_size=600))
@settings(max_examples=300, deadline=None)
def test_whatever_a_sandbox_writes_is_read_as_paths_under_the_tree_or_refused(text: str) -> None:
    try:
        found = read_listing(text)
    except SandboxError:
        return
    for path, said in found.items():
        assert _SAFELY_UNDER.fullmatch(path), path
        assert not any(_left_a_line(part) for part in path.split("/")), path
        assert _ASKED.fullmatch(said), said


@given(_PATH)
@settings(max_examples=150, deadline=None)
def test_a_path_said_to_be_runnable_that_the_listing_does_not_name_a_file_is_refused(
    path: str,
) -> None:
    # The line that says a file's owner may run it names a path the listing must have named a
    # file: one it named a directory, a link, another entry or nothing at all is refused.
    for written in (
        f"x ./{path}\n",
        f"d ./{path}\nx ./{path}\n",
        f"l {_written('elsewhere')}\t./{path}\nx ./{path}\n",
        f"o ./{path}\nx ./{path}\n",
    ):
        with pytest.raises(SandboxError, match="cannot read the listing of the work tree"):
            read_listing(written)


@given(_PATH)
@settings(max_examples=150, deadline=None)
def test_a_path_that_climbs_or_holds_an_empty_or_dotted_part_is_refused(path: str) -> None:
    for written in (
        f"./{path}/../x",
        f"./../{path}",
        f"./{path}//x",
        f"./{path}/./x",
        f"././{path}",
        f"./{path}/",
        f"/{path}",
        path,
    ):
        with pytest.raises(SandboxError, match="cannot read the listing of the work tree"):
            read_listing(f"d {written}\n")


def _written(target: str) -> str:
    """A link's target as the listing writes it: its bytes in hex and the line break `readlink`
    ends them with."""
    return target.encode().hex() + "0a"


_FIXED = (".git", "link", "empty")  # what the example makes beside the files it draws


def _shapeable(files: dict[str, tuple[bytes, bool]]) -> bool:
    """Whether the paths can all be files of one tree: none is a directory of another's, and
    none takes a name the example uses for its own."""
    paths = list(files)
    return not any(one.split("/")[0] in _FIXED for one in paths) and not any(
        other.startswith(one + "/") for one in paths for other in paths
    )


@given(
    st.dictionaries(
        # A file's own path: a lone dot and a doubled one name directories, and a file of the
        # tree is made at no other.
        st.lists(_NAME.filter(_a_part), min_size=1, max_size=3).map("/".join),
        st.tuples(st.binary(min_size=0, max_size=48), st.booleans()),
        min_size=1,
        max_size=6,
    )
)
@settings(max_examples=60, deadline=None)
def test_what_the_listing_says_of_a_tree_and_what_the_host_says_agree(
    files: dict[str, tuple[bytes, bool]],
) -> None:
    assume(_shapeable(files))
    with tempfile.TemporaryDirectory() as held:
        tree = Path(held)
        for path, (data, running) in files.items():
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(data)
            (tree / path).chmod(0o755 if running else 0o644)
        (tree / "empty").mkdir()
        (first,) = sorted(files)[:1]
        (tree / "link").symlink_to(first)
        (tree / ".git").mkdir()
        (tree / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")

        listed = read_listing(_listed_of(tree))
        described = describe(tree)

    assert _same_kind(listed) == _same_kind(described)
    assert listed["link"] == described["link"] == "l" + first
    assert "empty" in listed and ".git" not in listed
