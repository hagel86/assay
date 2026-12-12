"""What conftest does for the test session itself, beyond the builders and the fixtures."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import conftest
import pytest

import assay

_TESTS = Path(__file__).resolve().parent


def _laid_out_like_mutmut(root: Path) -> tuple[Path, Path]:
    """A source tree, and a copy of it under ``mutants/`` as mutmut makes one. The two
    ``assay/__init__.py`` files, the copy first."""
    files = []
    for tree in ("mutants/src", "src"):
        path = root / tree / "assay" / "__init__.py"
        path.parent.mkdir(parents=True)
        path.write_text("", encoding="utf-8")
        files.append(path)
    return files[0], files[1]


def test_under_mutmut_the_package_is_the_one_that_was_not_mutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # mutmut runs the tests from mutants/, a copy of the tree whose every function is
    # wrapped, and whose files import mutmut. The gateway's entry point is run by a bare
    # `python -S` out of a copy of the package staged beside `assay.__file__`, and there is
    # no mutmut to import there. So under mutmut the package is the one mutmut did not touch.
    mutated, unmutated = _laid_out_like_mutmut(tmp_path)
    monkeypatch.chdir(tmp_path / "mutants")
    monkeypatch.setattr(assay, "__file__", str(mutated))

    conftest.serve_the_unmutated_package()

    assert Path(assay.__file__) == unmutated


def test_anywhere_else_the_package_is_left_where_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutated, unmutated = _laid_out_like_mutmut(tmp_path)
    # In the repository itself, not in a copy of it.
    monkeypatch.chdir(tmp_path / "src")
    monkeypatch.setattr(assay, "__file__", str(unmutated))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == unmutated
    # In a copy with no original beside it, which is nothing to point at.
    monkeypatch.chdir(tmp_path / "mutants")
    monkeypatch.setattr(assay, "__file__", str(tmp_path / "mutants" / "pkg" / "__init__.py"))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == tmp_path / "mutants" / "pkg" / "__init__.py"
    # In a tree of another name that has the same layout beside it, as a worktree nested in
    # its repository has: the directory's name is what says it is mutmut's copy.
    nested = tmp_path / "nested" / "src" / "assay" / "__init__.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "nested")
    monkeypatch.setattr(assay, "__file__", str(nested))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == nested


def test_pytest_configure_is_what_points_it_there(tmp_path: Path) -> None:
    # Asked of a pytest of its own, started where mutmut starts one, with this conftest as
    # its plugin: the package is put right before the first test is collected.
    _laid_out_like_mutmut(tmp_path)
    (tmp_path / "mutants" / "tests").mkdir()
    probe = tmp_path / "mutants" / "tests" / "test_probe.py"
    probe.write_text(
        "from pathlib import Path\n\nimport assay\n\n\n"
        "def test_where_the_package_is() -> None:\n"
        '    print("ASSAY_FILE=" + str(Path(assay.__file__).resolve()))\n',
        encoding="utf-8",
    )
    site = tmp_path / "site"
    site.mkdir()
    # What a process started by mutmut finds: the package already imported from the copy.
    (site / "sitecustomize.py").write_text(
        "import assay\n"
        f"assay.__file__ = {str(tmp_path / 'mutants' / 'src' / 'assay' / '__init__.py')!r}\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-s",
            "-p",
            "no:cacheprovider",
            "-p",
            "conftest",
            str(probe),
        ],
        cwd=tmp_path / "mutants",
        env={**os.environ, "PYTHONPATH": f"{site}{os.pathsep}{_TESTS}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert f"ASSAY_FILE={tmp_path / 'src' / 'assay' / '__init__.py'}" in done.stdout, done.stdout
