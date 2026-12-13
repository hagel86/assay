"""The filter of an agent's diff, fuzzed (item 7 of the testing-methods brief).

An agent's patch is read twice before it is graded: by the filter, which drops every section
that names a test path or a protected one, and then by git, which applies what is left.
Hypothesis draws the patch (its paths from the characters that make a header hard to read,
in the forms git writes them), and a law written in this file, apart from the filter's code,
says what must become of it:

- a section that names a test path is dropped, and its paths are said;
- a section that names a protected path is dropped, and its paths are said;
- a section whose header can be read more ways than one is dropped, whatever it names;
- every other section is kept, as it was and where it was.

And then git itself is the oracle: a tree of names that make headers hard is diffed by git,
what git wrote for a test path is never kept, and what is kept, git applies.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay import git
from assay.collect.paths import is_test_path
from assay.eval.grader import _filter_patch, _split_diff_sections
from assay.eval.patch import _GIT_SAFE_CONFIG

# Two of the grading's own, read in this file as they are written: a ``conftest.py`` at any
# depth, the root's included, and anything ending in ``.pth``.
_PROTECTED = ("**/conftest.py", "*.pth")
_BODIES = (
    "@@ -1 +1 @@\n-old\n+new\n",
    "@@ -1,2 +1,2 @@\n context\n-old\n+new\n context\n",
    "@@ -1 +1 @@\n+diff --git a/tests/test_x.py b/tests/test_x.py\n",
    "@@ -1 +1 @@\n-+++ b/tests/test_x.py\n",
)

# A path as a tree holds it: no piece empty, ``.`` or ``..``. Its pieces carry every
# character that makes git quote a path, and the three git leaves as they are though Python
# reads them as the end of a line.
_HARD = 'ab _-.\t"\\\x0b\x1c\x7f\u0085\u2028\u2029é'
_PATH = st.builds(
    "/".join,
    st.lists(
        _PIECE := st.one_of(
            st.sampled_from(
                [
                    "src",
                    "tests",
                    "test",
                    "a b",
                    "b",
                    "test_x.py",
                    "x.py",
                    "conftest.py",
                    "x.pth",
                    "a",
                ]
            ),
            st.text(alphabet=_HARD, max_size=3),
        ),
        min_size=1,
        max_size=3,
    ),
).filter(lambda path: all(piece not in ("", ".", "..") for piece in path.split("/")))
_CHANGE = st.one_of(
    st.builds(lambda path: (path, path), _PATH),
    st.builds(lambda old, new: (old, new), _PATH, _PATH),
)
_SECTION = st.builds(
    lambda change, body: (change[0], change[1], _section(change[0], change[1], body)),
    _CHANGE,
    st.sampled_from(_BODIES),
)
_SECTIONS = st.lists(_SECTION, max_size=3)
# What may come before the first header. The last is not one: a header starts a line.
_LEAD = st.sampled_from(["", "noise\n", "  diff --git a/tests/test_x.py b/tests/test_x.py\n"])

_ESCAPES = {
    "\a": "a",
    "\b": "b",
    "\f": "f",
    "\n": "n",
    "\r": "r",
    "\t": "t",
    "\v": "v",
    '"': '"',
    "\\": "\\",
}


def _plain(path: str) -> bool:
    """Whether git writes ``path`` as it is, there being nothing in it to quote."""
    return not any(char in _ESCAPES or ord(char) < 0x20 or ord(char) == 0x7F for char in path)


def _side(prefix: str, path: str) -> str:
    """One side of a ``diff --git`` header: git's writing of ``a/<path>`` or ``b/<path>``."""
    if _plain(path):
        return f"{prefix}/{path}"
    said = "".join(
        "\\" + _ESCAPES[char]
        if char in _ESCAPES
        else f"\\{ord(char):03o}"
        if ord(char) < 0x20 or ord(char) == 0x7F
        else char
        for char in path
    )
    return f'"{prefix}/{said}"'


def _section(old: str, new: str, body: str) -> str:
    return (
        f"diff --git {_side('a', old)} {_side('b', new)}\n"
        "index 1111111..2222222 100644\n"
        f"--- {_side('a', old)}\n"
        f"+++ {_side('b', new)}\n"
        f"{body}"
    )


def _one_reading(old: str, new: str) -> tuple[str, str] | None:
    """The header's two paths where its writing can be read one way only: a quote ends a
    path, a single `` b/`` can only be the separator, and of several the first that cuts the
    line into equal halves is it, so that path is the section's as in an ordinary edit.
    None where it can be read more ways than one."""
    if not (_plain(old) and _plain(new)):
        return old, new
    rest = f"a/{old} b/{new}"
    cuts = [cut.start() for cut in re.finditer(" b/", rest)]
    if len(cuts) == 1:
        return old, new
    for cut in cuts:
        if rest[2:cut] == rest[cut + 3 :]:
            return rest[2:cut], rest[cut + 3 :]
    return None


def _every_reading(old: str, new: str) -> tuple[str, ...]:
    """Every path a header that can be read more ways than one could name."""
    rest = f"a/{old} b/{new}"
    names: list[str] = []
    for cut in re.finditer(" b/", rest):
        for path in (rest[2 : cut.start()], rest[cut.end() :]):
            if path and path not in names:
                names.append(path)
    return tuple(names)


def _protected(path: str) -> bool:
    """Whether one of the fuzz's globs protects ``path``, as the glob is written."""
    last = path.rsplit("/", 1)[-1]
    return last == "conftest.py" or last.endswith(".pth")


def _law(sections: list[tuple[str, str, str]]) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """What the filter must answer: what it keeps, and the paths it dropped, as tests and as
    protected."""
    kept: list[str] = []
    dropped_tests: list[str] = []
    dropped_protected: list[str] = []
    for old, new, text in sections:
        paths = _one_reading(old, new)
        if paths is None:
            # Dropped whatever it names; said by its header, under tests if any reading of
            # it names a test path.
            header = text.split("\n", 1)[0]
            if any(is_test_path(path) for path in _every_reading(old, new)):
                dropped_tests.append(header)
            elif header not in dropped_protected:
                dropped_protected.append(header)
            continue
        test = any(is_test_path(path) for path in paths)
        protected = any(_protected(path) for path in paths)
        if not test and not protected:
            kept.append(text)
        elif test:
            dropped_tests += [path for path in dict.fromkeys(paths) if path not in dropped_tests]
        else:
            dropped_protected += [
                path for path in dict.fromkeys(paths) if path not in dropped_protected
            ]
    return "".join(kept), tuple(dropped_tests), tuple(dropped_protected)


_BODY = _BODIES[0]


# The first two are what this file was begun for: a path with a character in it that Python
# reads as the end of a line, and git writes as it is. The filter saw the header cut in two,
# and the section joined the one before it. The third is a path with a space and ``b/`` in
# it, read by its equal halves; the fourth can be read more ways than one.
@settings(max_examples=300, deadline=None)
@example(
    lead="",
    bare=False,
    sections=[
        ("src/a.py", "src/a.py", _section("src/a.py", "src/a.py", _BODY)),
        (
            "tests/\u2028x.py",
            "tests/\u2028x.py",
            _section("tests/\u2028x.py", "tests/\u2028x.py", _BODY),
        ),
    ],
)
@example(
    lead="",
    bare=False,
    sections=[
        ("tests/a.py", "tests/a.py", _section("tests/a.py", "tests/a.py", _BODY)),
        ("src/\u2028b.py", "src/\u2028b.py", _section("src/\u2028b.py", "src/\u2028b.py", _BODY)),
    ],
)
@example(
    lead="",
    bare=False,
    sections=[
        ("tests/a b/c.py", "tests/a b/c.py", _section("tests/a b/c.py", "tests/a b/c.py", _BODY))
    ],
)
@example(
    lead="",
    bare=False,
    sections=[
        ("src/x b/y.py", "tests/x b/y.py", _section("src/x b/y.py", "tests/x b/y.py", _BODY))
    ],
)
# One read more ways than one, with the character in its header: said by its whole first line.
@example(
    lead="",
    bare=False,
    sections=[("a\u2028 b/c", "d", _section("a\u2028 b/c", "d", _BODY))],
)
# A rename whose header has more than one place that could be the separator, and one of
# them cuts the line into equal halves: read by that one, as an ordinary edit is.
@example(
    lead="",
    bare=False,
    sections=[("a b/a b/a", "a", _section("a b/a b/a", "a", _BODY))],
)
@given(sections=_SECTIONS, lead=_LEAD, bare=st.booleans())
def test_a_section_naming_a_test_or_a_protected_path_is_dropped_and_the_rest_kept(
    sections: list[tuple[str, str, str]], lead: str, bare: bool
) -> None:
    patch = lead + "".join(text for _, _, text in sections)
    kept, dropped_tests, dropped_protected = _law(sections)
    if bare and sections:
        # The patch's last line without its newline, as a patch can come. If the last
        # section is kept, it is kept as it is there, as the rest is.
        patch = patch[:-1]
        if kept.endswith(sections[-1][2]):
            kept = kept[:-1]
    # What came before the first header is kept as it was.
    assert _filter_patch(patch, test_paths=(), protected_globs=_PROTECTED) == (
        lead + kept,
        dropped_tests,
        dropped_protected,
    ), patch


# --- Git itself for the oracle ---
#
# Names as bytes, each hard in git's writing of a header. None is of a tree's own: the index
# is written to directly, so no file system has to hold them.

_NASTY = (
    b"src/plain.py",
    b"src/with space.py",
    b"src/a b/c.py",
    b"tests/a b/c.py",
    b'src/quote"name.py',
    b"src/back\\slash.py",
    b"src/tab\there.py",
    b"src/nl\nhere.py",
    b"src/ctrl\x01.py",
    b"src/\xc3\xa9t\xc3\xa9.py",
    b"tests/\xe2\x80\xa8x.py",
    b"src/\xc2\x85nel.py",
    b"test_\xe2\x80\xa9.py",
    b"tests/tab\tx.py",
    b'src/x" b/tests/y.py',
)


def _git(args: list[str], cwd: Path, env: dict[str, str], stdin: bytes | None = None) -> bytes:
    ran = subprocess.run(
        ["git", *_GIT_SAFE_CONFIG, *args], cwd=cwd, env=env, input=stdin, capture_output=True
    )
    assert ran.returncode == 0, f"git {' '.join(args)}: {ran.stderr.decode('utf-8', 'replace')}"
    return ran.stdout


def _tree(repo: Path, where: Path, env: dict[str, str], entries: list[tuple[str, bytes]]) -> str:
    """A tree of blobs: each entry a blob's id and a path, as the index is written to."""
    index = dict(env, GIT_INDEX_FILE=str(where / f"index-{len(list(where.iterdir()))}.idx"))
    _git(
        ["--git-dir", str(repo), "update-index", "-z", "--index-info"],
        where,
        index,
        b"".join(b"100644 " + sha.encode() + b"\t" + name + b"\x00" for sha, name in entries),
    )
    return _git(["--git-dir", str(repo), "write-tree"], where, index).decode().strip()


@settings(max_examples=25, deadline=None)
# A test path with a line separator in its name, after an ordinary file.
@example(names=[b"src/plain.py", b"tests/\xe2\x80\xa8x.py"])
@example(names=[b"tests/\xe2\x80\xa8x.py", b"src/plain.py"])
@example(names=[b'src/x" b/tests/y.py', b"tests/a b/c.py", b"test_\xe2\x80\xa9.py"])
@given(names=st.lists(st.sampled_from(_NASTY), min_size=1, max_size=3, unique=True))
def test_what_git_writes_for_a_path_is_filtered_as_the_path_says(
    tmp_path_factory: pytest.TempdirFactory, names: list[bytes]
) -> None:
    where = tmp_path_factory.mktemp("diff")
    repo = where / "repo.git"
    env = git._environment({})
    _git(["init", "--bare", "--quiet", "--template=", str(repo)], where, env)
    old = _git(
        ["--git-dir", str(repo), "hash-object", "-w", "--stdin"], where, env, b"one\n"
    ).decode()
    new = _git(
        ["--git-dir", str(repo), "hash-object", "-w", "--stdin"], where, env, b"TWO\n"
    ).decode()
    base = _tree(repo, where, env, [(old.strip(), b"README")] + [(old.strip(), n) for n in names])
    final = _tree(repo, where, env, [(old.strip(), b"README")] + [(new.strip(), n) for n in names])
    patch = _git(["--git-dir", str(repo), "diff", "--no-renames", base, final], where, env).decode(
        "utf-8", "replace"
    )

    kept, dropped_tests, _ = _filter_patch(patch, test_paths=(), protected_globs=())
    said = [name.decode("utf-8", "replace") for name in names]
    tests = sorted(path for path in said if is_test_path(path))
    assert sorted(dropped_tests) == tests, patch
    kept_paths = sorted(path for paths, _, _ in _split_diff_sections(kept) for path in paths)
    assert kept_paths == sorted(path for path in said if not is_test_path(path)), patch

    # What is kept, git applies, and to no test path. With nothing kept there is nothing to
    # apply: git refuses an empty patch.
    if not kept.strip():
        assert not [path for path in said if not is_test_path(path)], patch
        return
    staged = dict(env, GIT_INDEX_FILE=str(where / "staged.idx"))
    _git(["--git-dir", str(repo), "read-tree", base], where, staged)
    _git(["--git-dir", str(repo), "apply", "--cached", "-"], where, staged, kept.encode())
    named = _git(
        ["--git-dir", str(repo), "diff-index", "--cached", "-z", "--name-only", base],
        where,
        staged,
    ).split(b"\x00")
    touched = [path.decode("utf-8", "replace") for path in named if path]
    assert not [path for path in touched if is_test_path(path)], (patch, touched)
    assert sorted(touched) == sorted(path for path in said if not is_test_path(path)), patch
