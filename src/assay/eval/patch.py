"""Host-side patch extraction and safety vetting (EV7)."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from assay import git


@dataclass(frozen=True)
class Extracted:
    patch: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class Rejected:
    code: str
    detail: str


_GIT_SAFE_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.quotepath=false",
)


def _vet_tree(root: Path, skip: frozenset[str] = frozenset()) -> Rejected | None:
    """Walk ``root`` without following symlinks; skip only top-level ``.git``, and the paths in
    ``skip``, from ``root``, with all that is under them."""
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            return Rejected("unsafe_path", f"cannot scan {current}: {exc}")
        for entry in entries:
            name = entry.name
            if depth == 0 and name == ".git":
                continue
            if skip and os.path.relpath(entry.path, root).replace(os.sep, "/") in skip:
                continue
            if "\n" in name or "\r" in name or "\x00" in name or name == "..":
                return Rejected("unsafe_path", f"unsafe filename {name!r}")
            if depth > 0 and name == ".git":
                return Rejected("submodule", f"nested .git entry under {current.relative_to(root)}")
            try:
                st = os.lstat(entry.path)
            except OSError as exc:
                return Rejected("unsafe_path", f"cannot stat {name!r}: {exc}")
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                rel = Path(entry.path).relative_to(root).as_posix()
                return Rejected("symlink", f"symlink not allowed: {rel}")
            if stat.S_ISDIR(mode):
                stack.append((Path(entry.path), depth + 1))
            elif not stat.S_ISREG(mode):
                rel = Path(entry.path).relative_to(root).as_posix()
                return Rejected("unsafe_path", f"special file not allowed: {rel}")
    return None


def _run_git(
    args: Sequence[str], *, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = git._environment(extra_env)
    return subprocess.run(
        ["git", *_GIT_SAFE_CONFIG, *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )


def _index_tree(
    git_dir: Path, work_tree: Path, index_file: Path, skip: frozenset[str] = frozenset()
) -> str:
    extra = {"GIT_INDEX_FILE": str(index_file)}
    # After `--`: the tree, and what is left out of it, each path taken as written whatever
    # glob characters it holds.
    left_out = [f":(exclude,literal){path}" for path in sorted(skip)]
    _run_git(
        [
            "--git-dir",
            str(git_dir),
            "--work-tree",
            str(work_tree),
            "add",
            "--all",
            "--force",
            "--",
            ".",
            *left_out,
        ],
        extra_env=extra,
    )
    out = _run_git(["--git-dir", str(git_dir), "write-tree"], extra_env=extra)
    return out.stdout.decode("ascii").strip()


def extract_patch(
    base_tree: Path,
    final_tree: Path,
    *,
    allow_binary: bool = False,
    max_kb: int = 1024,
    exclude: Sequence[str] = (),
) -> Extracted | Rejected:
    """Extract a vetted unified diff from ``base_tree`` to ``final_tree`` on the host.

    ``exclude`` names paths, from each tree's root, that are neither vetted nor in the diff on
    either side, with all that is under them: what a setup command left in the tree, which is
    as little the agent's when it is missing as when it is there.
    """
    base_tree = Path(base_tree).resolve()
    final_tree = Path(final_tree).resolve()
    skip = frozenset(exclude)
    vet = _vet_tree(final_tree, skip)
    if vet is not None:
        return vet

    with tempfile.TemporaryDirectory(prefix="assay-patch-") as tmp:
        tmp_path = Path(tmp)
        git_dir = tmp_path / "repo.git"
        _run_git(["init", "--bare", "--quiet", "--template=", str(git_dir)])

        base_id = _index_tree(git_dir, base_tree, tmp_path / "base.idx", skip)
        final_id = _index_tree(git_dir, final_tree, tmp_path / "final.idx", skip)

        raw = _run_git(
            [
                "--git-dir",
                str(git_dir),
                "diff-tree",
                "-r",
                "--raw",
                "--no-renames",
                "-z",
                base_id,
                final_id,
            ]
        ).stdout
        if not raw:
            return Extracted(patch="", files=())

        files: list[str] = []
        parts = raw.split(b"\x00")
        i = 0
        while i + 1 < len(parts):
            meta = parts[i].decode("utf-8", "replace")
            path_bytes = parts[i + 1]
            i += 2
            if not meta.startswith(":"):
                continue
            tokens = meta[1:].split()
            old_mode, new_mode = tokens[0], tokens[1]
            rel = path_bytes.decode("utf-8", "surrogateescape")
            if new_mode == "120000" or old_mode == "120000":
                return Rejected("symlink", f"symlink mode in diff: {rel}")
            if new_mode == "160000" or old_mode == "160000":
                return Rejected("submodule", f"submodule mode in diff: {rel}")
            if rel.startswith("/") or ".." in Path(rel).parts or "\n" in rel or "\r" in rel:
                return Rejected("unsafe_path", f"unsafe diff path: {rel!r}")
            files.append(rel)

        numstat = _run_git(
            ["--git-dir", str(git_dir), "diff", "--numstat", "--no-renames", base_id, final_id]
        ).stdout.decode("utf-8", "replace")
        if not allow_binary:
            for line in numstat.splitlines():
                if line.startswith("-\t-\t"):
                    path = line.split("\t", 2)[2]
                    return Rejected("binary_file", f"binary file not allowed: {path}")

        diff_cmd = ["--git-dir", str(git_dir), "diff", "--no-renames"]
        if allow_binary:
            diff_cmd.append("--binary")
        diff_cmd.extend([base_id, final_id])
        patch_bytes = _run_git(diff_cmd).stdout
        if len(patch_bytes) > max_kb * 1024:
            return Rejected(
                "patch_too_large",
                f"patch is {len(patch_bytes)} bytes, exceeding {max_kb} KiB limit",
            )
        return Extracted(patch=patch_bytes.decode("utf-8", "replace"), files=tuple(sorted(files)))
