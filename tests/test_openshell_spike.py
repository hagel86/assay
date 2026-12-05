"""The EV18 spike: what the OpenShell backend rests on, checked against a real OpenShell.

Nothing in here runs by default. Each ``test_N_…`` is one assumption of the backend, numbered
as ``docs/OPENSHELL.md`` numbers them, and each skips, saying why, unless this host has what
the spike needs:

- ``openshell`` on the PATH, with a gateway that ``openshell status`` says is connected;
- ``ASSAY_TEST_OPENSHELL_IMAGE``, a real task image, pinned by digest, that the gateway's
  Docker knows;
- ``openshell-prover`` on the PATH, for the last item only.

One command runs the lot and prints what each one found::

    pytest -m openshell -rA tests/test_openshell_spike.py

Its output goes into ``docs/OPENSHELL.md``. A skipped test is not a pass: EV19 starts only
when that file records a pass, on the Linux mini PC, for items 1, 2, 3, 4, 5 and 9.

The one test that runs anywhere is of the safe filter that files copied out of a sandbox go
through (spec 5.2). It needs no OpenShell, so it carries no marker.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

openshell = pytest.mark.openshell

_CLI = shutil.which("openshell")
_IMAGE = os.environ.get("ASSAY_TEST_OPENSHELL_IMAGE", "")
_PINNED = re.compile(r"sha256:[0-9a-f]{64}")
# Set to retry with the sandbox's own working directory writable, if item 1 says it must be.
_WORKDIR_WRITABLE = os.environ.get("ASSAY_TEST_OPENSHELL_INCLUDE_WORKDIR", "") == "1"
# Everything the spike makes is named so, and what an earlier run left is deleted first.
_PREFIX = "assay-spike-"


# --- The safe filter (spec 5.2). Runs anywhere. ----------------------------------------------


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


def _archive(*members: tuple[str, bytes, bytes, str]) -> bytes:
    """A tar stream holding ``members``, each a name, a kind, contents and a link name."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, kind, data, linkname in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = linkname
            info.mode = 0o755
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
    return out.getvalue()


def test_the_filter_refuses_what_a_sandbox_must_not_hand_back(tmp_path: Path) -> None:
    good = ("good", tarfile.REGTYPE, b"fine\n", "")
    refused = {
        "a path that climbs out": ("../x", tarfile.REGTYPE, b"nope", ""),
        "a path that climbs out from lower down": ("a/../../x", tarfile.REGTYPE, b"", ""),
        "an absolute path": ("/etc/passwd", tarfile.REGTYPE, b"", ""),
        "a symlink": ("link", tarfile.SYMTYPE, b"", "good"),
        "a hard link": ("hard", tarfile.LNKTYPE, b"", "good"),
        "a device node": ("dev", tarfile.CHRTYPE, b"", ""),
        "a fifo": ("fifo", tarfile.FIFOTYPE, b"", ""),
    }
    for why, member in refused.items():
        dest = tmp_path / why.replace(" ", "-")
        # It comes after a file the filter would take, so the whole archive is what is refused.
        with pytest.raises(UnpackRefused):
            unpack(_archive(good, member), dest)
        assert not dest.exists() or list(dest.rglob("*")) == [], why

    # A link that is already at the destination cannot lead out of it either.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    dest = tmp_path / "through-a-link"
    dest.mkdir()
    (dest / "sub").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(UnpackRefused):
        unpack(_archive(("sub/b.bin", tarfile.REGTYPE, b"x", "")), dest)
    assert list(elsewhere.iterdir()) == []

    data = bytes(range(256)) * 3000
    dest = tmp_path / "clean"
    clean = _archive(
        (".", tarfile.DIRTYPE, b"", ""),
        ("sub", tarfile.DIRTYPE, b"", ""),
        ("sub/b.bin", tarfile.REGTYPE, data, ""),
        ("run.sh", tarfile.REGTYPE, b"#!/bin/sh\n", ""),
    )
    assert unpack(clean, dest) == 2
    assert (dest / "sub" / "b.bin").read_bytes() == data
    assert (dest / "run.sh").stat().st_mode & 0o777 == 0o755
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*")) == [
        "run.sh",
        "sub",
        "sub/b.bin",
    ]


# --- The OpenShell CLI. ----------------------------------------------------------------------


def _run(
    argv: Sequence[str],
    *,
    text: bool,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[Any]:
    """One command with this interpreter's environment under ``env``, its output kept."""
    return subprocess.run(
        list(argv),
        capture_output=True,
        check=False,
        text=text,
        timeout=timeout,
        env={**os.environ, **env} if env is not None else None,
    )


def _cli(
    *args: str,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """One ``openshell`` command, its output kept. A non-zero exit is not raised here."""
    assert _CLI is not None
    ran = _run([_CLI, *args], text=True, timeout=timeout, env=env)
    assert isinstance(ran.stdout, str)
    return ran


def _said(ran: subprocess.CompletedProcess[str]) -> str:
    """What a command printed when it went wrong."""
    return (ran.stderr.strip() or ran.stdout.strip())[-1500:]


def _exec(
    name: str,
    *command: str,
    timeout: int | None = None,
    workdir: str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``openshell sandbox exec`` on ``name``, through no login shell, its output kept."""
    args = ["sandbox", "exec", "-n", name, "--no-login-shell"]
    if timeout is not None:
        args += ["--timeout", str(timeout)]
    if workdir is not None:
        args += ["--workdir", workdir]
    for key, value in (env or {}).items():
        args += ["--env", f"{key}={value}"]
    # The CLI is given the sandbox's own limit again, and more, to come back by itself.
    waited = float(timeout + 120) if timeout is not None else 600.0
    return _cli(*args, "--", *command, timeout=waited)


def _python(name: str, inside: _Inside, code: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``code`` with the image's Python in the sandbox ``name``."""
    return _exec(name, inside.python, "-c", code, *args)


def _answered(ran: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """What a script in the sandbox printed, as ``name=json`` lines. Anything else is skipped."""
    answer: dict[str, Any] = {}
    for line in ran.stdout.splitlines():
        key, _, value = line.partition("=")
        try:
            answer[key] = json.loads(value)
        except ValueError:
            continue
    return answer


@contextmanager
def _sandbox(tag: str, *more: str, command: Sequence[str] = ()) -> Iterator[str]:
    """A detached sandbox from the task image, deleted however the block leaves it.

    With no ``command`` its main process is the shell OpenShell keeps for it. That is what
    a sandbox made with an upload has to be: an upload cannot go with a command.
    """
    name = f"{_PREFIX}{tag}-{uuid.uuid4().hex[:6]}"
    made = _cli(
        "sandbox",
        "create",
        "--from",
        _IMAGE,
        "--name",
        name,
        "--detach",
        "--output",
        "json",
        *more,
        *(("--", *command) if command else ()),
    )
    if made.returncode != 0:
        raise AssertionError(f"the sandbox {name} did not start: {_said(made)}")
    try:
        yield name
    finally:
        _cli("sandbox", "delete", name)


def _clean_leftovers() -> list[str]:
    """Delete the sandboxes an earlier run left, named with the spike's prefix."""
    listed = _cli("sandbox", "list", "-o", "json", timeout=120)
    names = sorted(set(re.findall(rf'"name"\s*:\s*"({_PREFIX}[^"]*)"', listed.stdout)))
    for name in names:
        _cli("sandbox", "delete", name, timeout=120)
    return names


# --- The strict policy. ----------------------------------------------------------------------

_STRICT = """\
version: 1
filesystem_policy:
  include_workdir: {workdir_writable}
  read_only:
{read_only}
  read_write:
{read_write}
landlock:
  compatibility: hard_requirement
process:
  run_as_user: "{user}"
  run_as_group: "{group}"
"""


@dataclass(frozen=True)
class _Inside:
    """What the task image offers, asked of a sandbox under OpenShell's default policy."""

    python: str
    home: str
    user: str
    group: str
    workdir: str
    abi: str
    tar: str
    uname: str

    def strict(self) -> str:
        """The strict policy for this image.

        Read-only everywhere but ``/work``, ``/tmp``, ``/dev/null`` and HOME; Landlock
        required; the workload as the user OpenShell picked for the image, never root.
        """
        read_only = [
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/etc",
            "/opt",
            "/app",
            "/var",
            "/home",
            "/root",
            "/proc",
            "/dev/urandom",
        ]
        read_write = ["/work", "/tmp", "/dev/null"]
        if self.home.startswith("/") and self.home != "/":
            read_write.append(self.home)
        # HOME may be one of them, as /root is. It is writable, so it leaves the read-only list.
        read_only = [path for path in read_only if path not in read_write]
        if self.workdir != "/" and not any(
            self.workdir == path or self.workdir.startswith(path + "/")
            for path in read_only + read_write
        ):
            read_only.append(self.workdir)

        def listed(paths: Sequence[str]) -> str:
            return "\n".join(f"    - {path}" for path in paths)

        return _STRICT.format(
            workdir_writable=str(_WORKDIR_WRITABLE).lower(),
            read_only=listed(read_only),
            read_write=listed(read_write),
            user=self.user,
            group=self.group,
        )


# What the image offers, asked from inside. The Landlock ABI is a syscall away:
# landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION) gives it, or -1.
_ABOUT = r"""
import ctypes, json, os, shutil, subprocess

def ran(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception as error:
        return type(error).__name__

libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(444, None, 0, 1)
why = "" if abi >= 0 else f"none (errno {ctypes.get_errno()})"
python = shutil.which("python3") or shutil.which("python") or ""
print("facts=" + json.dumps({
    "python": os.path.realpath(python),
    "home": os.environ.get("HOME", ""),
    "uid": os.getuid(),
    "gid": os.getgid(),
    "workdir": os.getcwd(),
    "abi": abi if abi >= 0 else why,
    "tar": shutil.which("tar") or "",
    "uname": ran(["uname", "-srm"]),
}))
"""


@pytest.fixture(scope="session")
def gateway() -> None:
    if _CLI is None:
        pytest.skip("the openshell CLI is not on the PATH. docs/OPENSHELL.md section 2 says how")
    status = _cli("status", "--output", "json", timeout=60)
    if status.returncode != 0 or "Connected" not in status.stdout:
        pytest.skip("no gateway answers `openshell status`: " + _said(status)[:300])
    print("openshell status:", status.stdout.strip())
    # No version command is documented. These are the two the docs' packages answer.
    for asked in (("--version",), ("version",)):
        version = _cli(*asked, timeout=30)
        if version.returncode == 0 and (version.stdout or version.stderr).strip():
            print(f"openshell {asked[0]}:", (version.stdout or version.stderr).strip()[:200])
            break


@pytest.fixture(scope="session")
def inside(gateway: None, tmp_path_factory: pytest.TempPathFactory) -> _Inside:
    if not _IMAGE:
        pytest.skip(
            "ASSAY_TEST_OPENSHELL_IMAGE is not set: a real task image, pinned by digest, is needed"
        )
    assert _PINNED.search(_IMAGE), "ASSAY_TEST_OPENSHELL_IMAGE must be pinned by digest"
    print("task image:", _IMAGE)
    print(
        "host kernel:",
        subprocess.run(["uname", "-r"], capture_output=True, text=True).stdout.strip(),
    )
    if shutil.which("docker"):
        print("docker:", _run(["docker", "--version"], text=True, timeout=30).stdout.strip())
        known = _run(
            ["docker", "image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", _IMAGE],
            text=True,
            timeout=60,
        )
        print(
            "the engine on this host knows the image:"
            if known.returncode == 0
            else "NOT KNOWN to docker on this host:",
            (known.stdout or known.stderr).strip()[:300],
        )
    leftovers = _clean_leftovers()
    if leftovers:
        print("deleted from an earlier run:", ", ".join(leftovers))
    with _sandbox("look") as name:
        found = _exec(name, "sh", "-c", "command -v python3 || command -v python")
        if found.returncode != 0:
            raise AssertionError(f"the task image has no python on its PATH: {_said(found)}")
        asked = _exec(name, found.stdout.strip(), "-c", _ABOUT)
    if asked.returncode != 0:
        raise AssertionError(f"the image did not say what it offers: {_said(asked)}")
    facts = _answered(asked)["facts"]
    print("inside the image, under the default policy:", facts)
    uid = int(facts["uid"])
    inside = _Inside(
        python=str(facts["python"]),
        home=str(facts["home"]),
        # OpenShell refuses root. Its own user is the fallback for an image whose is root.
        user=str(uid) if uid else "sandbox",
        group=str(facts["gid"]),
        workdir=str(facts["workdir"]),
        abi=str(facts["abi"]),
        tar=str(facts["tar"]),
        uname=str(facts["uname"]),
    )
    print(f"the strict policy runs the workload as {inside.user}:{inside.group}")
    return inside


@pytest.fixture(scope="session")
def policy(inside: _Inside, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The strict policy for this image, as the file the spike's sandboxes are given."""
    path = tmp_path_factory.mktemp("policy") / "strict.yaml"
    path.write_text(inside.strict(), encoding="utf-8")
    print("the strict policy:\n" + inside.strict())
    return path


@contextmanager
def _strict(tag: str, policy: Path, *more: str) -> Iterator[str]:
    with _sandbox(tag, "--policy", str(policy), *more) as name:
        yield name


# --- Item 1. ---------------------------------------------------------------------------------


@openshell
def test_1_a_sandbox_from_the_task_image_starts_under_the_strict_policy(
    inside: _Inside, policy: Path
) -> None:
    with _strict("strict", policy) as name:
        started = _exec(name, "true")
        assert started.returncode == 0, _said(started)
        print(f"item 1: started. In the image: {inside}")
        work = _exec(name, "sh", "-c", "ls -ld /work 2>&1")
        print(f"item 1: /work in the image: {work.stdout.strip() or _said(work)}")
        # Writable: /tmp and HOME. Not writable: /usr and /etc.
        writable = []
        for path in ("/tmp", inside.home or "/tmp", "/usr", "/etc"):
            tried = _exec(
                name, "sh", "-c", f"touch {path}/.assay-spike 2>/dev/null && echo yes || echo no"
            )
            writable.append(f"{path} {'yes' if tried.stdout.strip() == 'yes' else 'no'}")
            assert (tried.stdout.strip() == "yes") is (path in ("/tmp", inside.home)), (
                path,
                _said(tried),
            )
        print("item 1: writable?", ", ".join(writable))
