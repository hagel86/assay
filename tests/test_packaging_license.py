"""The built distributions carry the license: expression, wheel text, sdist file.

``license = "Apache-2.0"`` and ``license-files = ["LICENSE"]`` in ``pyproject.toml`` mean
nothing until a build turns them into what a user downloads: the wheel's metadata carries
``License-Expression: Apache-2.0`` and the license text under ``.dist-info/licenses/``, and
the sdist carries ``LICENSE`` at its top level with the same expression in its ``PKG-INFO``.
The build goes to a temporary directory, and must leave the repository tree untouched.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_EXPRESSION = "License-Expression: Apache-2.0"
_LICENSE_FILE_FIELD = "License-File: LICENSE"


def _uv() -> str:
    """The uv executable, whose presence the suite's own runner (`uv run pytest`) guarantees."""
    found = shutil.which("uv")
    if found is None:
        pytest.fail("uv is not on PATH; the suite is run with `uv run pytest`")
    return found


def _repository_status() -> str:
    """What the repository tree looks like to git, for the no-writes check."""
    done = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Both archives, built into a temporary directory that never touches the tree."""
    out = tmp_path_factory.mktemp("dist")
    before = _repository_status()
    # A dist/ left from earlier work is not the build's doing; only a new one counts.
    dist_existed = (_REPO_ROOT / "dist").exists()
    done = subprocess.run(
        [_uv(), "build", "--out-dir", str(out)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, f"uv build failed:\n{done.stdout}\n{done.stderr}"
    yield out
    assert _repository_status() == before, "the build wrote into the repository tree"
    assert dist_existed or not (_REPO_ROOT / "dist").exists(), (
        "the build wrote a dist/ into the repository"
    )


def _archive(dist: Path, pattern: str) -> Path:
    """The one built archive of the build that matches the pattern."""
    (found,) = dist.glob(pattern)
    return found


def _wheel_text(dist: Path, suffix: str) -> str:
    """One wheel member's text, found by the suffix of its full name."""
    with zipfile.ZipFile(_archive(dist, "*.whl")) as wheel:
        name = next((member for member in wheel.namelist() if member.endswith(suffix)), None)
        assert name is not None, f"no wheel member ends in {suffix!r}"
        return wheel.read(name).decode()


def _tar_text(tar: tarfile.TarFile, full_name: str) -> str:
    """One sdist member's text, named in full; the member must be in the archive."""
    assert full_name in tar.getnames(), f"{full_name} is missing from the sdist"
    member = tar.extractfile(full_name)
    assert member is not None
    return member.read().decode()


def test_wheel_metadata_and_licenses_dir_carry_the_license(dist: Path) -> None:
    metadata = _wheel_text(dist, ".dist-info/METADATA")
    assert _EXPRESSION in metadata
    assert _LICENSE_FILE_FIELD in metadata
    license_text = _wheel_text(dist, ".dist-info/licenses/LICENSE")
    assert "Apache License" in license_text
    assert "Copyright 2026 Sheldon Hagel" in license_text


def test_sdist_top_level_license_and_pkg_info_carry_the_license(dist: Path) -> None:
    with tarfile.open(_archive(dist, "*.tar.gz")) as tar:
        top = next(name for name in tar.getnames() if name.endswith("/PKG-INFO")).split("/")[0]
        pkg_info = _tar_text(tar, f"{top}/PKG-INFO")
        license_text = _tar_text(tar, f"{top}/LICENSE")
    assert _EXPRESSION in pkg_info
    assert _LICENSE_FILE_FIELD in pkg_info
    assert "Sheldon Hagel" in license_text
