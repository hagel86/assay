"""Acceptance tests for EV7: host-side patch extraction and vetting."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

from assay.eval.patch import Extracted, Rejected, extract_patch


def _seed_tree(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "keep.py").write_text("a = 1\n", encoding="utf-8")
    (root / "edit.py").write_text("val = 1\n", encoding="utf-8")
    (root / "delete_me.py").write_text("old = True\n", encoding="utf-8")
    script = root / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o644)
    return root


def _apply_patch_to_copy(base: Path, patch: str, dest: Path) -> None:
    shutil.copytree(base, dest)
    subprocess.run(
        ["git", "init", "--quiet", "--template=", str(dest)],
        check=True,
        capture_output=True,
    )
    if patch:
        subprocess.run(
            ["git", "-C", str(dest), "apply", "-"],
            input=patch.encode("utf-8"),
            check=True,
            capture_output=True,
        )


def test_modified_added_deleted_and_mode_change_round_trip_with_git_apply(tmp_path: Path) -> None:
    base = _seed_tree(tmp_path / "base")
    final = tmp_path / "final"
    shutil.copytree(base, final)

    (final / "edit.py").write_text("val = 2\n", encoding="utf-8")
    (final / "added.py").write_text("new = 3\n", encoding="utf-8")
    (final / "delete_me.py").unlink()
    (final / "run.sh").chmod(0o755)

    res = extract_patch(base, final)
    assert isinstance(res, Extracted)
    assert set(res.files) == {"edit.py", "added.py", "delete_me.py", "run.sh"}
    assert "new mode 100755" in res.patch

    rebuilt = tmp_path / "rebuilt"
    _apply_patch_to_copy(base, res.patch, rebuilt)
    assert (rebuilt / "edit.py").read_text(encoding="utf-8") == "val = 2\n"
    assert (rebuilt / "added.py").read_text(encoding="utf-8") == "new = 3\n"
    assert not (rebuilt / "delete_me.py").exists()
    assert bool((rebuilt / "run.sh").stat().st_mode & stat.S_IXUSR)


def test_malicious_dot_git_inside_final_tree_is_ignored_and_not_executed(tmp_path: Path) -> None:
    base = _seed_tree(tmp_path / "base")
    final = tmp_path / "final"
    shutil.copytree(base, final)

    pwned = tmp_path / "pwned"
    dot_git = final / ".git"
    (dot_git / "hooks").mkdir(parents=True)
    (dot_git / "HEAD").write_text("ref: refs/heads/forged\n", encoding="utf-8")
    (dot_git / "config").write_text(
        f"[core]\n\tfsmonitor = touch {pwned}\n\thooksPath = {dot_git / 'hooks'}\n",
        encoding="utf-8",
    )
    hook = dot_git / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {pwned}\n", encoding="utf-8")
    hook.chmod(0o755)

    res = extract_patch(base, final)
    assert res == Extracted(patch="", files=())
    assert not pwned.exists()


def test_identical_tree_produces_empty_valid_patch(tmp_path: Path) -> None:
    base = _seed_tree(tmp_path / "base")
    final = tmp_path / "final"
    shutil.copytree(base, final)
    assert extract_patch(base, final) == Extracted(patch="", files=())


def test_rejects_symlink_submodule_binary_and_oversized_with_distinct_codes(
    tmp_path: Path,
) -> None:
    base = _seed_tree(tmp_path / "base")
    codes: set[str] = set()

    # 1. Symlink
    f_sym = tmp_path / "sym"
    shutil.copytree(base, f_sym)
    os.symlink("/etc/passwd", f_sym / "evil_link")
    r_sym = extract_patch(base, f_sym)
    assert isinstance(r_sym, Rejected)
    codes.add(r_sym.code)

    # 2. Submodule (nested git repository with commit)
    f_sub = tmp_path / "sub"
    shutil.copytree(base, f_sub)
    nested = f_sub / "vendor"
    nested.mkdir()
    subprocess.run(["git", "init", "--quiet", str(nested)], check=True)
    (nested / "x.py").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(nested), "add", "x.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(nested),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e",
            "commit",
            "-m",
            "nested",
        ],
        check=True,
        capture_output=True,
    )
    r_sub = extract_patch(base, f_sub)
    assert isinstance(r_sub, Rejected)
    codes.add(r_sub.code)

    # 3. Binary file (disallowed by default; allowed when allow_binary=True)
    f_bin = tmp_path / "bin"
    shutil.copytree(base, f_bin)
    (f_bin / "data.bin").write_bytes(b"\x00\x01\x02\xff\xfe\x00binary")
    r_bin = extract_patch(base, f_bin, allow_binary=False)
    assert isinstance(r_bin, Rejected)
    codes.add(r_bin.code)
    assert isinstance(extract_patch(base, f_bin, allow_binary=True), Extracted)

    # 4. Patch over max_kb
    f_big = tmp_path / "big"
    shutil.copytree(base, f_big)
    (f_big / "big.txt").write_text("x" * 4096 + "\n", encoding="utf-8")
    r_big = extract_patch(base, f_big, max_kb=1)
    assert isinstance(r_big, Rejected)
    codes.add(r_big.code)

    assert len(codes) == 4


def test_rejects_unsafe_filename_with_newline_without_raising(tmp_path: Path) -> None:
    base = _seed_tree(tmp_path / "base")
    final = tmp_path / "final"
    shutil.copytree(base, final)
    (final / "bad\nname.py").write_text("x = 1\n", encoding="utf-8")

    res = extract_patch(base, final)
    assert isinstance(res, Rejected)
    assert res.code == "unsafe_path"
