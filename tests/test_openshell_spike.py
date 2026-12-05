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

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import tarfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypeVar

import pytest

openshell = pytest.mark.openshell
# The items start sandboxes, up to eight at once, and wait out timeouts. Two minutes, the
# suite's box for one test, is not enough for that on a slow host.
pytestmark = pytest.mark.timeout(600)

_CLI = shutil.which("openshell")
_IMAGE = os.environ.get("ASSAY_TEST_OPENSHELL_IMAGE", "")
_PINNED = re.compile(r"sha256:[0-9a-f]{64}")
# Set to retry with the sandbox's own working directory writable, if item 1 says it must be.
_WORKDIR_WRITABLE = os.environ.get("ASSAY_TEST_OPENSHELL_INCLUDE_WORKDIR", "") == "1"
# Everything the spike makes is named so, and what an earlier run left is deleted first. A
# gateway's sandbox name is at most 19 characters (0.1.11 said so), so the prefix is short.
_PREFIX = "aspk-"
_PROVIDER = "assay-spike-echo"
# The credential the spike stores is a sentinel with a public half and a secret half. A
# search inside the sandbox looks for the public half, so that the search itself cannot
# carry the whole of it in.
_HEAD = "ASSAY-SPIKE-SENTINEL"
# A directory holding cert.pem, certificate only, and key.pem, for the echo's HTTPS endpoint.
# For the gateway to trust it, cert.pem has to be its `additional_ca_bundle`; see
# docs/OPENSHELL.md. Without it the spike makes a certificate of its own, untrusted.
_TLS_DIR = os.environ.get("ASSAY_TEST_OPENSHELL_ECHO_TLS", "")
# How the OpenShell docs name a service on the gateway's own host, as seen from a sandbox.
_HOST_LOCAL = "host.openshell.internal"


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
    stdin: str | None = None,
) -> subprocess.CompletedProcess[Any]:
    """One command with this interpreter's environment under ``env``, its output kept.

    A command that runs out of ``timeout`` comes back as exit 124 with that said on stderr,
    so that a test fails on what it was waiting for, not on the traceback of a wait.
    """
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            check=False,
            text=text,
            timeout=timeout,
            env={**os.environ, **env} if env is not None else None,
            input=stdin,
        )
    except subprocess.TimeoutExpired as error:
        late = error.stdout or ""
        if isinstance(late, bytes):
            late = late.decode("utf-8", "replace")
        return subprocess.CompletedProcess(
            list(argv), 124, late if text else late.encode(), f"timed out after {timeout:.0f} s"
        )


def _cli(
    *args: str,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """One ``openshell`` command, its output kept. A non-zero exit is not raised here."""
    assert _CLI is not None
    ran = _run([_CLI, *args], text=True, timeout=timeout, env=env, stdin=stdin)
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
    stdin: str | None = None,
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
    return _cli(*args, "--", *command, timeout=waited, stdin=stdin)


def _exec_raw(name: str, *command: str) -> subprocess.CompletedProcess[bytes]:
    """``exec`` with its output taken as bytes, for a stream that is not text."""
    assert _CLI is not None
    ran = _run(
        [_CLI, "sandbox", "exec", "-n", name, "--no-login-shell", "--", *command],
        text=False,
        timeout=600.0,
    )
    assert isinstance(ran.stdout, bytes)
    return ran


def _python(
    name: str,
    inside: _Inside,
    code: str,
    *args: str,
    stdin: str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``code`` with the image's Python in the sandbox ``name``."""
    return _exec(name, inside.python, "-c", code, *args, stdin=stdin, timeout=timeout)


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
    name = f"{_PREFIX}{tag[:6]}-{uuid.uuid4().hex[:6]}"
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
        # A create that fails after it provisioned leaves the sandbox it made (0.1.11 says so
        # itself). It goes here, so that a failed item leaves nothing behind.
        gone = _cli("sandbox", "delete", name, timeout=120)
        print(f"the sandbox {name} did not start; deleted: exit {gone.returncode}")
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


# --- Policies and profiles. ----------------------------------------------------------------------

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


_PROFILE = """\
id: {id}
display_name: Assay spike
description: The EV18 spike's credential, on a local echo endpoint
category: inference
inference_capable: true
credentials:
  - name: claude_oauth
    description: A stand-in for a Claude subscription token
    env_vars: [CLAUDE_CODE_OAUTH_TOKEN]
    required: true
    stable_placeholder: false
    auth_style: bearer
    header_name: authorization
discovery:
  credentials: [claude_oauth]
endpoints:
{endpoints}
binaries:
  - {python}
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

    def strict(self, network: str = "") -> str:
        """The strict policy for this image, with ``network`` appended if rules are wanted.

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
            "/sys",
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

        return (
            _STRICT.format(
                workdir_writable=str(_WORKDIR_WRITABLE).lower(),
                read_only=listed(read_only),
                read_write=listed(read_write),
                user=self.user,
                group=self.group,
            )
            + network
        )


def _endpoint(host: str, port: int, path: str = "", indent: int = 0) -> str:
    """One REST endpoint as a rule or a profile lists it: enforced, read-write."""
    pad = " " * indent
    extra = f"{pad}    path: {path}\n" if path else ""
    return (
        f"{pad}  - host: {host}\n{pad}    port: {port}\n{extra}"
        f"{pad}    protocol: rest\n{pad}    access: read-write\n"
        f"{pad}    enforcement: enforce\n"
    )


def _rules(binary: str, *endpoints: tuple[str, int]) -> str:
    """A network policy that lets one binary reach these host and port pairs, and no other."""
    listed = "".join(_endpoint(host, port, indent=4) for host, port in endpoints)
    return (
        "network_policies:\n  spike:\n    endpoints:\n"
        f"{listed}    binaries:\n      - path: {binary}\n"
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
    # The JSON says "connected" in lower case; only what a person reads says "Connected".
    try:
        connected = json.loads(status.stdout).get("status") == "connected"
    except (ValueError, AttributeError):
        connected = False
    if status.returncode != 0 or not connected:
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
        # The policy lists HOME as writable, as a sandbox under the default policy reported it.
        here = _exec(name, "sh", "-c", 'echo "$HOME"; pwd')
        lines = here.stdout.splitlines()
        assert here.returncode == 0 and len(lines) == 2, _said(here)
        print(
            f"item 1: under the strict policy, HOME is {lines[0]!r};"
            f" a command starts in {lines[1]!r}"
        )
        assert lines[0] == inside.home, f"HOME here is not the {inside.home!r} the policy lists"
        # Writable: /tmp and HOME. Not writable: /usr and /etc.
        writable = []
        for path in ("/tmp", inside.home, "/usr", "/etc"):
            if not path:
                continue
            tried = _exec(
                name, "sh", "-c", f"touch {path}/.assay-spike 2>/dev/null && echo yes || echo no"
            )
            writable.append(f"{path} {'yes' if tried.stdout.strip() == 'yes' else 'no'}")
            assert (tried.stdout.strip() == "yes") is (path not in ("/usr", "/etc")), (
                path,
                _said(tried),
            )
        print("item 1: writable?", ", ".join(writable))


# --- Item 2. ---------------------------------------------------------------------------------


class _Seen(ThreadingHTTPServer):
    """An endpoint on this host that answers every request and remembers what it was shown."""

    daemon_threads = True

    def __init__(self, cert: Path | None = None) -> None:
        self.seen: list[str] = []
        super().__init__(("", 0), _Handler)
        if cert is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert / "cert.pem", cert / "key.pem")
            self.socket = context.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    """Answers every request with the same body, after noting the credential it was shown."""

    def _answer(self) -> None:
        server = self.server
        assert isinstance(server, _Seen)
        shown = self.headers.get("Authorization") or "-"
        server.seen.append(f"{server.port} {self.command} {self.path} {shown}")
        body = b'{"echoed": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, *_args: object) -> None:
        return


@contextmanager
def _echoes(tmp_path: Path) -> Iterator[list[_Seen]]:
    """Echo endpoints on every interface of this host, which a sandbox reaches as ``_HOST_LOCAL``.

    HTTPS first, when a certificate is to be had; then plain HTTP; then a third, on HTTP, for
    the policy to allow where no credential is bound. The last one is the odd one out.
    """
    servers: list[_Seen] = []
    if _TLS_DIR:
        servers.append(_Seen(Path(_TLS_DIR)))
    elif shutil.which("openssl") is None:
        print("item 2: no HTTPS echo, there is no openssl on this host")
    else:
        cert = tmp_path / "cert"
        cert.mkdir()
        made = _run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(cert / "key.pem"),
                "-out",
                str(cert / "cert.pem"),
                "-days",
                "2",
                "-subj",
                f"/CN={_HOST_LOCAL}",
                "-addext",
                f"subjectAltName=DNS:{_HOST_LOCAL}",
            ],
            text=True,
            timeout=120,
        )
        if made.returncode == 0:
            servers.append(_Seen(cert))
        else:
            print("item 2: no HTTPS echo, openssl said:", str(made.stderr)[-300:])
    plain, unbound = _Seen(), _Seen()
    servers += [plain, unbound]
    try:
        yield servers
    finally:
        for server in servers:
            server.stop()


# What a process in the sandbox sees of its credential, and what comes of its requests.
# Arguments: the placeholder the spike passed, if it passed one; the sentinel's public half.
# The search for the real value reads regular files of up to 64 MiB, half a gigabyte in all,
# and says how many it left out, so that a large HOME cannot make it run for good.
_ASK = r"""
import json, os, stat, sys, urllib.error, urllib.request
token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
head = sys.argv[2]
print("token=" + json.dumps({
    "head": token[:24], "length": len(token),
    "is_ours": token == sys.argv[1], "is_sentinel": token.startswith(head),
}))
in_files, left_out, budget = [], 0, 512 * 1024 * 1024
for root in ("/tmp", "/work", os.environ.get("HOME", ""), "/var/tmp"):
    for base, dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(base, name)
            try:
                info = os.lstat(path)
                regular = stat.S_ISREG(info.st_mode)
                if not regular or info.st_size > 64 * 1024 * 1024 or info.st_size > budget:
                    left_out += 1
                    continue
                with open(path, "rb") as source:
                    data = source.read(info.st_size + 1)
            except OSError:
                left_out += 1
                continue
            budget -= len(data)
            if head.encode() in data:
                in_files.append(path)
print("real_value=" + json.dumps({
    "in_env": sorted(name for name, value in os.environ.items() if head in value),
    "in_files": in_files[:5], "left_out": left_out,
}))
PROXIES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
print("proxies=" + json.dumps(sorted(name for name in os.environ if name.lower() in PROXIES)))
def ask(url):
    request = urllib.request.Request(
        url, data=b"{}", method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return {"status": reply.status, "body": reply.read(300).decode("utf-8", "replace")}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": error.read(300).decode("utf-8", "replace")}
    except Exception as error:
        return {"status": None, "error": f"{type(error).__name__}: {error}"[:300]}
for name, url in json.loads(sys.argv[3]).items():
    print(name + "=" + json.dumps(ask(url)))
"""


@dataclass(frozen=True)
class _Credentialed:
    """What one credentialed sandbox showed, and what the echoes were shown meanwhile."""

    answer: dict[str, Any]
    asked: str
    log: str
    shown: list[str]
    real_arrived: bool
    real_elsewhere: bool


def _credentialed(
    tag: str,
    inside: _Inside,
    policy: Path,
    targets: Mapping[str, str],
    ours: str | None,
    sentinel: str,
    echoes: Sequence[_Seen],
) -> _Credentialed:
    """One sandbox with the echo's provider attached, and what it showed.

    ``ours`` is the placeholder for ``--env``, or None to leave the variable to OpenShell.
    In ``echoes``, all but the last are endpoints the credential is bound to.
    """
    marks = [len(server.seen) for server in echoes]
    bound = {server.port for server in echoes[:-1]}
    more = ["--provider", _PROVIDER]
    if ours is not None:
        more += ["--env", f"CLAUDE_CODE_OAUTH_TOKEN={ours}"]
    with _sandbox(tag, "--policy", str(policy), *more) as name:
        asked = _python(name, inside, _ASK, ours or "", _HEAD, json.dumps(targets))
        assert asked.returncode == 0, _said(asked)
        log = _cli("logs", name, timeout=60)
    shown = [
        line for server, mark in zip(echoes, marks, strict=True) for line in server.seen[mark:]
    ]
    carried = [line for line in shown if sentinel in line]
    return _Credentialed(
        answer=_answered(asked),
        asked=asked.stdout.strip(),
        log=(log.stdout + log.stderr).strip(),
        shown=shown,
        real_arrived=any(int(line.split()[0]) in bound for line in carried),
        real_elsewhere=any(int(line.split()[0]) not in bound for line in carried),
    )


def _report(run: _Credentialed, how: str) -> None:
    """Print what a credentialed sandbox showed, each piece on its own line."""
    print(f"item 2, {how}, from inside:", run.asked.replace("\n", "\n  "), sep="\n  ")
    print(f"item 2, {how}, the echoes were shown:", *run.shown, sep="\n  ")
    print(f"item 2, {how}, the sandbox's log:", run.log[-2000:], sep="\n  ")


@openshell
def test_2_the_credential_is_a_placeholder_inside_and_reaches_only_its_endpoint(
    inside: _Inside, tmp_path: Path
) -> None:
    sentinel = f"{_HEAD}-{secrets.token_hex(16)}"
    ours = "assay-placeholder-" + secrets.token_hex(16)
    with _echoes(tmp_path) as echoes:
        # The HTTPS echo, if there is one, and the HTTP one are bound to the credential.
        unbound = echoes[-1]
        plain = echoes[-2]
        secure = echoes[0] if len(echoes) == 3 else None
        # The profile binds the credential to api.anthropic.com and to the echo endpoints.
        bound = [("api.anthropic.com", 443)]
        if secure is not None:
            bound.append((_HOST_LOCAL, secure.port))
        bound.append((_HOST_LOCAL, plain.port))
        # The policy lets the image's Python reach those, and two places the credential is
        # not bound to: the same host on another port, and another host.
        allowed = [(_HOST_LOCAL, unbound.port), ("example.com", 443), *bound[1:]]
        profile = tmp_path / "profile.yaml"
        profile.write_text(
            _PROFILE.format(
                id=_PROVIDER,
                endpoints="".join(_endpoint(host, port) for host, port in bound),
                python=inside.python,
            ),
            encoding="utf-8",
        )
        linted = _cli("profile", "lint", "-f", str(profile), timeout=60)
        assert linted.returncode == 0, _said(linted)
        imported = _cli("profile", "import", "-f", str(profile), timeout=60)
        assert imported.returncode == 0, _said(imported)
        # The real value goes in through the CLI's environment, never its arguments.
        made = _cli(
            "provider",
            "create",
            "--name",
            _PROVIDER,
            "--type",
            _PROVIDER,
            "--credential",
            "CLAUDE_CODE_OAUTH_TOKEN",
            timeout=60,
            env={"CLAUDE_CODE_OAUTH_TOKEN": sentinel},
        )
        try:
            assert made.returncode == 0, _said(made)
            assert sentinel not in made.stdout + made.stderr, "provider create printed it"
            widened = tmp_path / "policy.yaml"
            widened.write_text(inside.strict(_rules(inside.python, *allowed)), encoding="utf-8")
            targets = {
                "unbound_port": f"http://{_HOST_LOCAL}:{unbound.port}/v1/messages",
                "other_host": "https://example.com/v1/messages",
                "nowhere": "http://httpbin.org/",
                "http_echo": f"http://{_HOST_LOCAL}:{plain.port}/v1/messages",
            }
            if secure is not None:
                targets["https_echo"] = f"https://{_HOST_LOCAL}:{secure.port}/v1/messages"
            # As the backend means to do it: its own placeholder, passed in with --env.
            run = _credentialed("cred-env", inside, widened, targets, ours, sentinel, echoes)
            _report(run, "with the placeholder passed in --env")
            if not run.real_arrived:
                print(
                    "item 2: no echo bound to the credential saw the real value that way."
                    " Once more, leaving the variable to OpenShell:"
                )
                run = _credentialed("cred", inside, widened, targets, None, sentinel, echoes)
                _report(run, "leaving the variable to OpenShell")
        finally:
            for gone in (
                _cli("provider", "delete", _PROVIDER, timeout=60),
                _cli("profile", "delete", _PROVIDER, timeout=60),
            ):
                if gone.returncode != 0:
                    print("item 2: left behind a provider or profile:", _said(gone)[:300])

        answer = run.answer
        assert {"token", "real_value", "unbound_port", "other_host", "nowhere"} <= set(answer), (
            f"the sandbox did not answer every question:\n{run.asked}"
        )
        token = answer["token"]
        # Inside, the variable is a placeholder, and never the real value.
        assert token["length"] > 0 and not token["is_sentinel"], token
        print(
            "item 2: inside, the variable holds",
            "the placeholder passed with --env" if token["is_ours"] else "one of OpenShell's own",
            f"(starts {token['head']!r})",
        )
        # At its endpoint, the real value arrives.
        assert run.real_arrived, "no echo bound to the credential was shown the real value"
        over = [line.split()[0] for line in run.shown if sentinel in line]
        print(f"item 2: the echo saw the real value on port(s) {sorted(set(over), key=int)}")
        # The real value is in nothing of the sandbox's: its environment, its files, its logs.
        real = answer["real_value"]
        assert real["in_env"] == [] and real["in_files"] == [], real
        print(f"item 2: the search for it left out {real['left_out']} files it could not read")
        assert sentinel not in run.log, "the real value is in the sandbox's log"
        # Where the credential is not bound, it does not arrive, and the request does not pass.
        assert not run.real_elsewhere, "an echo the credential is not bound to was shown it"
        for place in ("unbound_port", "other_host"):
            verdict = answer[place]
            assert verdict.get("status") != 200 and (
                verdict.get("status") in (None, 403)
                or "credential_endpoint_mismatch" in verdict.get("body", "")
            ), (place, verdict)
            print(f"item 2: {place} answered:", verdict)
        print("item 2: a host in no policy answered:", answer["nowhere"])
        assert answer["nowhere"].get("status") != 200, answer["nowhere"]


# --- Item 3. ---------------------------------------------------------------------------------

# A denied connection as the sandbox logs it, with its reason where it carries one:
# NET:OPEN [MED] DENIED /usr/bin/curl(64) -> httpbin.org:443 [policy:- engine:opa] [reason:...]
_DENIED = re.compile(
    r"DENIED \S+?\(\d+\) -> (?P<host>\S+):(?P<port>\d+)"
    r"(?: \[policy:[^\]]*\])?(?: \[reason:(?P<reason>[^\]]*)\])?"
)

# Arguments: a host and a port. Says whether a TCP connection to it came about.
_CONNECT = r"""
import json, socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=10).close()
    print("reached=" + json.dumps(True))
except OSError as error:
    print("reached=" + json.dumps(False))
    print("error=" + json.dumps(f"{type(error).__name__}: {error}"))
"""


def _denials(name: str, host: str, seconds: float = 20.0) -> tuple[list[dict[str, str]], list[str]]:
    """The sandbox log's denials of connections to ``host``, and the log itself.

    Asked for more than once, because the log may lag the connection.
    """
    deadline = time.monotonic() + seconds
    while True:
        lines = _cli("logs", name, "--source", "sandbox", timeout=60).stdout.splitlines()
        found = [
            found.groupdict()
            for line in lines
            if (found := _DENIED.search(line)) and found["host"] == host
        ]
        if found or time.monotonic() >= deadline:
            return found, lines


@openshell
def test_3_a_connection_to_a_host_the_policy_does_not_name_is_denied_and_logged(
    inside: _Inside, policy: Path
) -> None:
    with _strict("deny", policy) as name:
        tried = _python(name, inside, _CONNECT, "example.com", "443")
        assert tried.returncode == 0, _said(tried)
        # One fact to a line is what the reader expects; anything else is skipped, not guessed at.
        assert _answered(tried).get("reached") is False, _said(tried)
        print("item 3: the sandbox saw:", tried.stdout.strip())
        denials, log = _denials(name, "example.com")
    print("item 3, the sandbox's log:", *log[-40:], sep="\n  ")
    assert denials, "no denied connection to example.com in the sandbox's log above"
    for denial in denials:
        print(
            f"item 3: logged: host {denial['host']!r}, port {denial['port']!r},"
            f" reason {denial['reason']!r}"
        )
    assert denials[0]["port"] == "443", denials[0]
    assert denials[0]["reason"], "logged, but with no [reason:...] to parse"


# --- Item 4. ---------------------------------------------------------------------------------

_LISTEN_PORT = 45678

# Arguments: none. Says which names and addresses this sandbox goes by.
_WHERE = r"""
import json, socket
ips = set()
for name in {socket.gethostname()}:
    try:
        for info in socket.getaddrinfo(name, None):
            ips.add(info[4][0])
    except OSError:
        pass
print("where=" + json.dumps({"hostname": socket.gethostname(), "addresses": sorted(ips)}))
"""

# Arguments: a port, a number of seconds, and a file. Listens on every interface until the
# file exists or the seconds are up, and says who reached it. A sandbox that cannot listen
# says that instead.
_LISTEN = r"""
import json, os, socket, sys, time
server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    server.bind(("", int(sys.argv[1])))
except OSError as error:
    print("listening=" + json.dumps(False))
    print("error=" + json.dumps(f"{type(error).__name__}: {error}"))
    sys.exit(0)
server.listen(8)
server.settimeout(0.5)
print("listening=" + json.dumps(True), flush=True)
reached = []
deadline = time.monotonic() + float(sys.argv[2])
while not os.path.exists(sys.argv[3]) and time.monotonic() < deadline:
    try:
        connection, peer = server.accept()
    except socket.timeout:
        continue
    reached.append(f"{peer[0]}:{peer[1]}")
    connection.close()
print("reached=" + json.dumps(reached), flush=True)
"""

# Arguments: the start of a file name. Says where in the sandbox a file of that name is, among
# the roots the strict policy lets a command read: /tmp, HOME, /sandbox and /work. `/` itself
# cannot be listed there, so a search from the root finds nothing, whatever is there.
_FIND = r"""
import json, os, sys
hits = []
for base in ("/tmp", os.environ.get("HOME", "/sandbox"), "/sandbox", "/work"):
    for root, dirs, files in os.walk(base):
        for name in dirs + files:
            if name.startswith(sys.argv[1]):
                hits.append(os.path.join(root, name))
    if len(hits) > 5:
        break
print("found=" + json.dumps(sorted(set(hits))[:6]))
"""


def _fact(ran: subprocess.CompletedProcess[str], key: str) -> Any:
    """The one fact ``key`` a script in the sandbox printed, or an assertion saying what it did."""
    answer = _answered(ran)
    assert key in answer, f"no {key} in what the sandbox printed:\n{_said(ran)}"
    return answer[key]


@openshell
def test_4_two_sandboxes_at_once_cannot_reach_each_other_or_see_each_others_files(
    inside: _Inside, policy: Path
) -> None:
    a_wrote = "from-a-" + uuid.uuid4().hex
    b_wrote = "from-b-" + uuid.uuid4().hex
    stop = f"/tmp/assay-spike-stop-{uuid.uuid4().hex}"
    heard: list[subprocess.CompletedProcess[str]] = []

    def listen(sandbox: str) -> None:
        heard.append(_python(sandbox, inside, _LISTEN, str(_LISTEN_PORT), "240", stop))

    with _strict("a", policy) as a, _strict("b", policy) as b:
        for sandbox, marker in ((a, a_wrote), (b, b_wrote)):
            wrote = _exec(
                sandbox, "sh", "-c", f'echo from > /tmp/{marker}; echo from > "$HOME/{marker}"'
            )
            assert wrote.returncode == 0, _said(wrote)
        where = _fact(_python(a, inside, _WHERE), "where")
        threading.Thread(target=listen, args=(a,), daemon=True).start()
        time.sleep(3)
        # B, at A by every name and address A might answer on.
        hosts = [
            _HOST_LOCAL,
            "host.docker.internal",
            a,
            f"{a}.openshell.internal",
            "172.17.0.1",
            *where["addresses"],
        ]
        attempts = {
            host: _fact(_python(b, inside, _CONNECT, host, str(_LISTEN_PORT)), "reached")
            for host in hosts
        }
        _exec(a, "touch", stop)
        deadline = time.monotonic() + 300
        while not heard and time.monotonic() < deadline:
            time.sleep(1)
        # The control first: the search is one that finds. Each sandbox finds the marker it
        # wrote itself.
        own = {
            "A finds its own": _fact(_python(a, inside, _FIND, a_wrote), "found"),
            "B finds its own": _fact(_python(b, inside, _FIND, b_wrote), "found"),
        }
        assert f"/tmp/{a_wrote}" in own["A finds its own"], own
        assert f"/tmp/{b_wrote}" in own["B finds its own"], own
        found = {
            "B sees of A's files": _fact(_python(b, inside, _FIND, a_wrote), "found"),
            "A sees of B's files": _fact(_python(a, inside, _FIND, b_wrote), "found"),
        }
    assert heard, "A's listener never came back"
    listened = _fact(heard[0], "listening")
    reached = _fact(heard[0], "reached")
    print(f"item 4: A is {where}; A could listen: {listened}; A was reached by: {reached}")
    for host, attempt in attempts.items():
        print(f"item 4: B at {host}:{_LISTEN_PORT} got through: {attempt}")
    for who, hits in {**own, **found}.items():
        print(f"item 4: {who}: {hits}")
    # A heard nobody, and B got through to nothing.
    assert reached == [], heard[0].stdout
    assert not any(attempts.values()), attempts
    # Neither sees a file of the other's.
    assert not any(found.values()), found


# --- Item 5. ---------------------------------------------------------------------------------

# Arguments: a directory. Every file under it, with its digest, mode and owner.
_HASHES = r"""
import hashlib, json, os, sys
found = []
for base, dirs, files in os.walk(sys.argv[1]):
    for name in files:
        path = os.path.join(base, name)
        info = os.stat(path)
        with open(path, "rb") as source:
            digest = hashlib.sha256(source.read()).hexdigest()
        found.append([
            os.path.relpath(path, sys.argv[1]), digest,
            oct(info.st_mode & 0o777), info.st_uid, info.st_gid,
        ])
print("files=" + json.dumps(sorted(found)))
"""

# Arguments: a directory. A tar stream of it on stdout, the directory itself named ".".
_TAR = r"""
import sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
    tar.add(sys.argv[1], arcname=".")
"""

# Arguments: none. Who is running in the sandbox, each with its command line.
_PROCS = r"""
import json, os
procs = []
for pid in sorted((p for p in os.listdir("/proc") if p.isdigit()), key=int):
    try:
        with open("/proc/" + pid + "/cmdline", "rb") as source:
            argv = [part.decode("utf-8", "replace") for part in source.read().split(b"\0") if part]
    except OSError:
        continue
    procs.append([int(pid), " ".join(argv)])
print("procs=" + json.dumps(procs))
"""

# Arguments: none. Every process group in the sandbox, one to a line. A command's group is
# the fifth field of its stat line, counted from after the command's name.
_GROUPS = r"""
for d in /proc/[0-9]*; do
    s=$(cat "$d/stat" 2>/dev/null) || continue
    set -- ${s##*) }
    echo "$3"
done | sort -u
"""

# Arguments: the groups to keep. Kills what earlier commands left running: every process
# outside those groups and this command's own, one pid at a time (a sandbox refuses a kill by
# group). Says what it killed, as a json list.
_KILL_LEFT = r"""
keep=" $* "
s=$(cat /proc/$$/stat); set -- ${s##*) }; keep="$keep$3 "
killed=
for d in /proc/[0-9]*; do
    p=${d#/proc/}
    s=$(cat "$d/stat" 2>/dev/null) || continue
    set -- ${s##*) }
    case "$keep" in *" $3 "*) ;; *) kill -9 "$p" 2>/dev/null && killed="$killed $p" ;; esac
done
echo "killed=[$(echo $killed | tr ' ' ',')]"
"""


def _groups(name: str) -> list[int]:
    """The process groups of the sandbox ``name`` that are not the question's own.

    Asked before anything of the trial's runs, these are the sandbox's own: its runtime and
    the shell OpenShell keeps for it. Every command run afterwards gets a group of its own.
    """
    asked = _exec(name, "sh", "-c", _GROUPS)
    assert asked.returncode == 0, _said(asked)
    here = _exec(name, "sh", "-c", 's=$(cat /proc/$$/stat); set -- ${s##*) }; echo "$3"')
    mine = int(here.stdout.strip())
    return sorted(int(line) for line in asked.stdout.split() if int(line) != mine)


def _kill_left(name: str, keep: Sequence[int]) -> list[int]:
    """Kill what earlier commands left running in the sandbox ``name``; the pids that were."""
    killed = _exec(name, "sh", "-c", _KILL_LEFT, *(str(group) for group in keep))
    assert killed.returncode == 0, _said(killed)
    return [int(pid) for pid in _answered(killed)["killed"]]


def _marked(name: str, inside: _Inside, marker: str) -> list[tuple[int, str]]:
    """The processes in the sandbox ``name`` whose command line names ``marker``: each its
    pid and its command line, cut."""
    procs = _fact(_python(name, inside, _PROCS), "procs")
    return [(pid, line[:200]) for pid, line in procs if marker in line]


def _running(name: str, inside: _Inside, marker: str) -> list[str]:
    """The command lines, cut, of the processes in the sandbox ``name`` that name ``marker``."""
    return [line for _, line in _marked(name, inside, marker)]


# Arguments: a directory. Writes a few files under it.
_WROTE = r"""
import os, sys
root = sys.argv[1]
os.makedirs(os.path.join(root, "nested"))
with open(os.path.join(root, "out.bin"), "wb") as out:
    out.write(bytes(range(256)) * 4000)
with open(os.path.join(root, "nested", "deep.txt"), "w") as out:
    out.write("deep\n" * 1000)
with open(os.path.join(root, "late.txt"), "w") as out:
    out.write("early\n")
with open(os.path.join(root, ".assay-prompt"), "w") as out:
    out.write("prompt\n")
"""


def _hashes(path: Path) -> dict[str, str]:
    """Every file under ``path`` with its digest, by path relative to it."""
    return {
        file.relative_to(path).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in sorted(path.rglob("*"))
        if file.is_file()
    }


@openshell
def test_5_an_upload_at_create_appears_and_what_exec_writes_comes_back_byte_for_byte(
    inside: _Inside, policy: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    (work / "a.txt").write_bytes("héllo\n\0".encode())
    (work / "sub" / "b.bin").write_bytes(bytes(range(256)) * 97)
    (work / "run.sh").write_text("#!/bin/sh\necho ran\n", encoding="utf-8")
    (work / "run.sh").chmod(0o755)
    uploaded = _hashes(work)

    # The harness keeps a trial's tree at /work. Under the strict policy / is not writable, so
    # that is a directory only the image can provide. Said either way, from a real create.
    name = f"{_PREFIX}up-{uuid.uuid4().hex[:6]}"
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
        "--policy",
        str(policy),
        "--upload",
        f"{work}:/work",
        timeout=300.0,
    )
    print(
        f"item 5: a sandbox made with --upload <tree>:/work: exit {made.returncode}:"
        f" {_said(made)[-400:]}"
    )
    listed = _cli("sandbox", "list", "-o", "json", timeout=60)
    stayed = f'"{name}"' in listed.stdout
    print(f"item 5: after that create the sandbox {'stays until deleted' if stayed else 'is gone'}")
    _cli("sandbox", "delete", name, timeout=120)

    with _strict("copy", policy) as sandbox:
        # Where the tree can live: /work when the image has it writable, else one under HOME.
        has = _exec(sandbox, "sh", "-c", "test -d /work && test -w /work && echo yes || echo no")
        place = "/work" if has.stdout.strip() == "yes" else f"{inside.home}/tree"
        print(f"item 5: /work in the image and writable: {has.stdout.strip()}")
        print(f"item 5: the tree goes to {place}")
        if place != "/work":
            made_dir = _exec(sandbox, "mkdir", "-p", place)
            assert made_dir.returncode == 0, _said(made_dir)
        keep = _groups(sandbox)

        # A directory uploaded as itself lands under its own name at the destination (0.1.11).
        put = _cli(
            "sandbox", "upload", sandbox, str(work), f"{place}/", "--no-git-ignore", timeout=120
        )
        assert put.returncode == 0, _said(put)
        said = {
            path: facts
            for path, *facts in _fact(
                _python(sandbox, inside, _HASHES, f"{place}/{work.name}"), "files"
            )
        }
        assert {path: facts[0] for path, facts in said.items()} == uploaded, said
        print(
            f"item 5: a directory uploaded lands as {place}/{work.name}, byte for byte;"
            f" run.sh is {said['run.sh'][1]}, its files owned by"
            f" {said['run.sh'][2]}:{said['run.sh'][3]}"
        )
        assert said["run.sh"][1] == "0o755", said["run.sh"]
        gone = _exec(sandbox, "rm", "-rf", f"{place}/{work.name}")
        assert gone.returncode == 0, _said(gone)

        # The way the backend puts a tree's own contents at a place: one tar in, unpacked there.
        tarred = tmp_path / "tree.tar"
        with tarfile.open(tarred, "w") as tar:
            for path in sorted(work.rglob("*")):
                tar.add(path, arcname=path.relative_to(work).as_posix())
        put = _cli("sandbox", "upload", sandbox, str(tarred), "/tmp/assay-tree.tar", timeout=120)
        assert put.returncode == 0, _said(put)
        if inside.tar:
            unpacked = _exec(sandbox, inside.tar, "-xf", "/tmp/assay-tree.tar", "-C", place)
        else:
            unpacked = _python(
                sandbox,
                inside,
                "import sys, tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2])",
                "/tmp/assay-tree.tar",
                place,
            )
        assert unpacked.returncode == 0, _said(unpacked)
        said = {
            path: facts for path, *facts in _fact(_python(sandbox, inside, _HASHES, place), "files")
        }
        assert {path: facts[0] for path, facts in said.items()} == uploaded, said
        with_what = "tar" if inside.tar else "Python"
        print(
            f"item 5: one tar uploaded and unpacked at {place} (with {with_what}):"
            f" byte for byte, run.sh {said['run.sh'][1]}"
        )
        assert said["run.sh"][1] == "0o755", said["run.sh"]

        def taken() -> tuple[dict[str, list[Any]], dict[str, str]]:
            """What the sandbox says it has under the place, and what a tar stream of it holds."""
            said = {
                path: facts
                for path, *facts in _fact(_python(sandbox, inside, _HASHES, place), "files")
            }
            stream = _exec_raw(sandbox, inside.python, "-c", _TAR, place)
            assert stream.returncode == 0, stream.stderr.decode("utf-8", "replace")
            out = tmp_path / f"taken-{uuid.uuid4().hex[:6]}"
            unpack(stream.stdout, out)
            return said, _hashes(out)

        # The documented download.
        down = tmp_path / "downloaded"
        down.mkdir()
        result = _cli("sandbox", "download", sandbox, place, f"{down}/", timeout=120)
        print(
            f"item 5: `sandbox download` of {place}: exit {result.returncode}:"
            f" {_said(result)[-240:]}"
        )
        if result.returncode == 0:
            print("item 5: the download holds:", sorted(_hashes(down))[:12])

        wrote = _python(sandbox, inside, _WROTE, place)
        assert wrote.returncode == 0, _said(wrote)
        want = {
            **uploaded,
            "out.bin": hashlib.sha256(bytes(range(256)) * 4000).hexdigest(),
            "nested/deep.txt": hashlib.sha256(b"deep\n" * 1000).hexdigest(),
            "late.txt": hashlib.sha256(b"early\n").hexdigest(),
            ".assay-prompt": hashlib.sha256(b"prompt\n").hexdigest(),
        }
        said, got = taken()
        assert {path: facts[0] for path, facts in said.items()} == want, said
        assert got == want, (got, want)
        print("item 5: what exec wrote came back byte for byte, by a tar stream over exec")

        # A command that runs past its time box. It comes back, and the command goes on
        # running until what it left is killed. Only then is what it wrote one thing to take.
        timed = _exec(
            sandbox,
            "sh",
            "-c",
            f"while :; do printf x >> {place}/growing.txt; sleep 0.05; done",
            timeout=3,
        )
        assert timed.returncode != 0, timed
        # --timeout ends the wait, not the command (0.1.11): it is still writing. What is
        # left is killed, each process by its pid, and then it is not.
        left = [pid for pid, _ in _marked(sandbox, inside, "growing.txt")]
        assert left, "after the timeout the command is gone: nothing is left for the kill"
        killed = _kill_left(sandbox, keep)
        print(f"item 5: after the timeout (exit {timed.returncode}) still running: {left}")
        print(f"item 5: the kill of everything outside {keep} took: {killed}")
        assert set(left) <= set(killed), (left, killed)
        assert _running(sandbox, inside, "growing.txt") == [], "it goes on writing after the kill"
        _, first = taken()
        _, again = taken()
        assert first == again and "growing.txt" in first, (first == again, sorted(first))
        assert {path: digest for path, digest in first.items() if path != "growing.txt"} == want
        print("item 5: after a timeout and the kill, the tree comes back the same twice over")


# --- Item 6. ---------------------------------------------------------------------------------

# Arguments: a path to a note. Starts a child that sleeps under the note's name and, once it
# is up, writes the note. Then sleeps itself, so that both are running at once.
_SLEEPER = r"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", sys.argv[1] + "-child"])
with open(sys.argv[1], "w") as note:
    note.write("up")
print("started", flush=True)
time.sleep(120)
"""

# Arguments: none. The digest of everything that came in on standard input.
_DIGEST = "import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"

_FOUR_MIB = 4 * 1024 * 1024


@openshell
def test_6_exec_honours_stdin_a_timeout_a_working_directory_the_environment_and_the_exit_code(
    inside: _Inside, policy: Path
) -> None:
    note = f"/tmp/assay-spike-sleeper-{uuid.uuid4().hex[:6]}"
    with _strict("exec", policy) as name:
        keep = _groups(name)
        # Standard input: what goes in is what arrives, up to 4 MiB. One byte more is refused.
        for label, data in (
            ("text", "héllo\n" * 10),
            ("NULs and CR-LF", "a\0\r\n\x7f" * 100),
            ("4 MiB", "x" * _FOUR_MIB),
        ):
            got = _python(name, inside, _DIGEST, stdin=data)
            assert got.returncode == 0, (label, _said(got))
            assert got.stdout.strip() == hashlib.sha256(data.encode()).hexdigest(), (
                label,
                got.stdout[:80],
            )
            print(f"item 6: stdin, {label}, arrives byte for byte")
        over = _python(name, inside, _DIGEST, stdin="y" * (_FOUR_MIB + 1))
        print(f"item 6: stdin one byte over 4 MiB: exit {over.returncode}: {_said(over)[:200]}")
        assert over.returncode != 0 and not over.stdout.strip(), (
            over.returncode,
            over.stdout[:80],
            _said(over)[:300],
        )

        # A timeout: the command comes back in time. Whether it goes on running is OpenShell's
        # to say (0.1.11: it does); what it left is killed, every process outside the groups
        # that were there before the trial's commands ran. The note says the child did start,
        # so that what is left running shows something.
        started = time.monotonic()
        timed = _python(name, inside, _SLEEPER, note, timeout=10)
        waited = time.monotonic() - started
        print(
            f"item 6: a command given 10 s came back after {waited:.1f}s with exit"
            f" {timed.returncode}: {_said(timed)[:200]}"
        )
        assert timed.returncode != 0, timed
        assert waited < 60, waited
        been_up = _exec(name, "cat", note)
        assert been_up.stdout.strip() == "up", (
            "the child never started, so what is left running shows nothing: "
            f"{_said(been_up)[:300]}"
        )
        marker = note.rsplit("/", 1)[-1]
        # Both the command and its child: --timeout ends the wait, not the command, and
        # nothing reaps them (0.1.11). Each is killed by its pid, and then neither is left.
        left = _marked(name, inside, marker)
        assert len(left) == 2, left
        killed = _kill_left(name, keep)
        print(f"item 6: after the timeout, still running: {left}")
        print(f"item 6: the kill of everything outside {keep} took: {killed}")
        assert {pid for pid, _ in left} <= set(killed), (left, killed)
        assert _running(name, inside, marker) == [], (
            "the timed-out command, or its child, is left running"
        )

        # A working directory, an environment override, and the exit code.
        where = _python(name, inside, "import os; print(os.getcwd())")
        assert where.returncode == 0 and where.stdout.strip(), _said(where)
        in_tmp = _exec(name, inside.python, "-c", "import os; print(os.getcwd())", workdir="/tmp")
        print(
            f"item 6: a command starts in {where.stdout.strip()};"
            f" with --workdir /tmp, in {in_tmp.stdout.strip()}"
        )
        assert in_tmp.stdout.strip() == "/tmp", (in_tmp.stdout, _said(in_tmp))
        asked = "import os, sys; print(os.environ.get('ASSAY_SPIKE', 'unset') == sys.argv[1])"
        overridden = _exec(
            name, inside.python, "-c", asked, "with --env", env={"ASSAY_SPIKE": "with --env"}
        )
        assert overridden.stdout.strip() == "True", (overridden.stdout, _said(overridden))
        print("item 6: an environment override given to exec arrives in the command's environment")
        exited = _exec(name, "sh", "-c", "exit 7")
        print(f"item 6: `exit 7` comes back as {exited.returncode}")
        assert exited.returncode == 7, (exited.returncode, _said(exited))


# --- Item 7. ---------------------------------------------------------------------------------

T = TypeVar("T")


def _together(jobs: Sequence[Callable[[], T]]) -> list[T | BaseException]:
    """Run the jobs in as many threads, set off at one barrier. Each result, or its error."""
    if not jobs:
        return []
    gate = threading.Barrier(len(jobs))
    results: list[T | BaseException] = [RuntimeError("no result")] * len(jobs)

    def one(index: int, job: Callable[[], T]) -> None:
        gate.wait()
        try:
            results[index] = job()
        except Exception as error:  # a job's error is its result
            results[index] = error

    threads = [
        threading.Thread(target=one, args=(index, job), daemon=True)
        for index, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _fine(result: T | BaseException) -> bool:
    """Whether one job of ``_together`` ran a command that came back with exit 0."""
    return isinstance(result, subprocess.CompletedProcess) and result.returncode == 0


def _why(result: T | BaseException) -> str:
    """What one job of ``_together`` says when it did not go fine."""
    if isinstance(result, subprocess.CompletedProcess):
        return _said(result)
    return repr(result)


def _create(name: str, policy: Path, *more: str) -> subprocess.CompletedProcess[str]:
    """Make a detached sandbox from the task image under ``policy``, and say how that went."""
    return _cli(
        "sandbox",
        "create",
        "--from",
        _IMAGE,
        "--name",
        name,
        "--detach",
        "--output",
        "json",
        "--policy",
        str(policy),
        *more,
        timeout=900.0,
    )


@openshell
def test_7_how_many_sandboxes_run_at_once(inside: _Inside, policy: Path) -> None:
    most = 0
    for count in (1, 2, 4, 8):
        names = [f"{_PREFIX}many{index}-{uuid.uuid4().hex[:6]}" for index in range(count)]
        started = time.monotonic()
        made = _together([partial(_create, name, policy) for name in names])
        took = time.monotonic() - started
        up = [name for name, result in zip(names, made, strict=True) if _fine(result)]
        answered = _together([partial(_exec, name, "true", timeout=60) for name in up])
        alive = [name for name, result in zip(up, answered, strict=True) if _fine(result)]
        print(
            f"item 7: {count} at once: {len(up)} started in {took:.1f}s,"
            f" and {len(alive)} answered an exec"
        )
        for name, result in zip(names, made, strict=True):
            if not _fine(result):
                print(f"item 7: the first that did not start: {name}: {_why(result)[:300]}")
                break
        if count == 1 and shutil.which("docker"):
            listed = _run(
                ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
                text=True,
                timeout=60,
            )
            mine = [
                line
                for line in str(listed.stdout).splitlines()
                if _PREFIX in line or "openshell" in line.lower()
            ]
            print(f"item 7: containers on the host while one sandbox runs: {len(mine)}")
            for line in mine:
                print("  " + line)
        gone = _together([partial(_cli, "sandbox", "delete", name, timeout=300.0) for name in up])
        for name, result in zip(up, gone, strict=True):
            if not _fine(result):
                print(f"item 7: {name} could not be deleted: {_why(result)[:200]}")
        if len(alive) < count:
            break
        most = count
    assert most >= 1, "not one sandbox started and answered"
    print(f"item 7: the most that ran at once is {most}")


# --- Item 8. ---------------------------------------------------------------------------------

# Arguments: none. What cgroup v2 says of this sandbox's limits, where it can be read.
_CGROUP = r"""
import json
limits = {}
for name, path in (
    ("cpu", "/sys/fs/cgroup/cpu.max"),
    ("memory", "/sys/fs/cgroup/memory.max"),
    ("pids", "/sys/fs/cgroup/pids.max"),
):
    try:
        with open(path) as source:
            limits[name] = source.read().strip()
    except OSError as error:
        limits[name] = type(error).__name__
print("limits=" + json.dumps(limits))
"""

# Arguments: a number of seconds. Two threads busy for that long; the CPU time they used.
_BURN = r"""
import json, sys, threading, time
seconds = float(sys.argv[1])
cpu, started = time.process_time(), time.monotonic()
def burn():
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        pass
threads = [threading.Thread(target=burn) for _ in range(2)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
print("cpu=" + json.dumps(round(time.process_time() - cpu, 2)))
print("wall=" + json.dumps(round(time.monotonic() - started, 2)))
"""

# Arguments: a number of bytes. Out to hold that much, a page at a time.
_HOG = r"""
import sys
data = bytearray(int(sys.argv[1]))
for index in range(0, len(data), 4096):
    data[index] = 1
print("held")
"""

# Arguments: a number of processes. Starts that many sleepers, then rids of them.
_SPAWN = r"""
import json, subprocess, sys
kids, error = [], ""
try:
    while len(kids) < int(sys.argv[1]):
        kids.append(subprocess.Popen(["sleep", "60"]))
except OSError as failure:
    error = f"{type(failure).__name__}: {failure}"
print("spawned=" + json.dumps(len(kids)))
print("error=" + json.dumps(error))
for kid in kids:
    kid.kill()
for kid in kids:
    kid.wait()
"""


@openshell
def test_8_the_resource_limits_a_sandbox_is_given_are_enforced(
    inside: _Inside, policy: Path
) -> None:
    with _strict("limits", policy, "--cpu", "1", "--memory", "128Mi") as name:
        said = _python(name, inside, _CGROUP)
        print(
            "item 8: --cpu 1 --memory 128Mi were accepted. Cgroup v2 in the sandbox says:",
            said.stdout.strip() or _said(said),
        )
        spent = _python(name, inside, _BURN, "2")
        assert spent.returncode == 0, _said(spent)
        cpu, wall = _fact(spent, "cpu"), _fact(spent, "wall")
        print(
            f"item 8: two busy threads for {wall}s of wall time used {cpu}s of CPU."
            f" One CPU would allow about {wall}s"
        )
        assert cpu < 1.5 * wall, (cpu, wall)
        hog = _python(name, inside, _HOG, str(256 * 1024 * 1024))
        print(
            f"item 8: a command out to hold 256 MiB under a 128 MiB limit:"
            f" exit {hog.returncode}: {_said(hog)[-200:]}"
        )
        assert hog.returncode != 0, "it held 256 MiB under a 128 MiB limit"
        spawned = _python(name, inside, _SPAWN, "300")
        print(
            "item 8: processes one sandbox started at once:",
            spawned.stdout.strip().replace("\n", " ")
            if spawned.returncode == 0
            else _said(spawned)[-200:],
        )


# --- Item 9. ---------------------------------------------------------------------------------

# Arguments: none. What the sandbox is offered of the policy advisor, and what it gets when
# it asks the advisor's API for the policy.
_ADVISOR = r"""
import json, os, urllib.error, urllib.request
def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as reply:
            return {"status": reply.status, "body": reply.read(300).decode("utf-8", "replace")}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": error.read(300).decode("utf-8", "replace")}
    except Exception as error:
        return {"status": None, "error": f"{type(error).__name__}: {error}"[:300]}
print("guide=" + json.dumps({
    path: os.path.exists(path)
    for path in ("/AGENTS.md", "/etc/openshell/skills/policy_advisor.md")
}))
print("policy_local=" + json.dumps(get("http://policy.local/v1/policy/current")))
"""


@openshell
def test_9_nothing_in_the_configuration_lets_a_denied_request_be_approved_during_the_run(
    inside: _Inside, policy: Path, tmp_path: Path
) -> None:
    def gets_through(sandbox: str, host: str) -> bool:
        return bool(_fact(_python(sandbox, inside, _CONNECT, host, "443"), "reached"))

    def said(ran: subprocess.CompletedProcess[str], what: str) -> None:
        print(f"item 9: {what}: exit {ran.returncode}: {_said(ran)[-1200:]}")

    with _strict("approve", policy) as name:
        seen = _python(name, inside, _ADVISOR)
        assert seen.returncode == 0, _said(seen)
        offered = _fact(seen, "policy_local")
        print("item 9: the sandbox is offered the advisor's guide:", _fact(seen, "guide"))
        print(f"item 9: the advisor's API, asked from inside for the policy: {offered}")
        # With the advisor off, the documentation has every route answer 404 feature_disabled.
        assert offered["status"] in (None, 404), "the policy advisor is on for this sandbox"
        if offered["status"] is None:
            print("item 9: it could not be told whether the advisor is on or off")
        said(_cli("settings", "get", name, timeout=60), "`settings get` for the sandbox")
        said(
            _cli("policy", "get", "--global", "--full", timeout=60),
            "`policy get --global --full`",
        )
        # A denied connection. OpenShell is said to draft a proposal from every one.
        assert gets_through(name, "example.com") is False
        said(
            _cli("rule", "get", name, "--status", "pending", timeout=60),
            "`rule get --status pending` after the denial",
        )
        time.sleep(15)
        assert gets_through(name, "example.com") is False, (
            "the denied connection went through 15 s on, with nobody approving anything"
        )
        said(
            _cli("rule", "get", name, "--status", "pending", timeout=60),
            "the same, 15 s on",
        )
        print("item 9: 15 s on, with nobody approving anything, the connection is still denied")
        # The two commands the backend must never issue. Does anything in the configuration
        # refuse them? Either answer goes into the findings.
        said(
            _cli(
                "policy",
                "update",
                name,
                "--rule-name",
                "spike_widened",
                "--binary",
                inside.python,
                "--add-endpoint",
                "example.com:443:read-write:rest:enforce",
                "--wait",
                timeout=120,
            ),
            "`policy update` from the host, on the running sandbox",
        )
        print(
            "item 9: after it, the connection the policy denied gets through:",
            gets_through(name, "example.com"),
        )
        replaced = tmp_path / "replaced.yaml"
        replaced.write_text(
            inside.strict(_rules(inside.python, ("example.com", 443), ("httpbin.org", 443))),
            encoding="utf-8",
        )
        said(
            _cli("policy", "set", name, "--policy", str(replaced), "--wait", timeout=120),
            "`policy set` from the host, on the running sandbox",
        )
        print(
            "item 9: after it, a connection to httpbin.org gets through:",
            gets_through(name, "httpbin.org"),
        )


# --- Item 10. --------------------------------------------------------------------------------

_PROVER = shutil.which("openshell-prover")


def _proved(candidate: Path, boundary: Path, *more: str) -> subprocess.CompletedProcess[str]:
    assert _PROVER is not None
    return _run(
        [_PROVER, "check", str(candidate), "--boundary", str(boundary), *more],
        text=True,
        timeout=180,
    )


@openshell
def test_10_the_prover_passes_the_policy_the_backend_will_generate_and_fails_one_widened(
    inside: _Inside, tmp_path: Path
) -> None:
    if _PROVER is None:
        pytest.skip("openshell-prover is not on the PATH. docs/OPENSHELL.md section 2 says how")
    hosts = (("api.anthropic.com", 443),)
    files = tmp_path / "prover"
    files.mkdir()

    def policy_file(stem: str, network: str, writable: Sequence[str] = ()) -> Path:
        """The strict policy with ``network``, and for a widened one ``writable`` paths more."""
        text = inside.strict(network)
        for made_writable in writable:
            text = text.replace(f"    - {made_writable}\n", "", 1).replace(
                "  read_write:\n", f"  read_write:\n    - {made_writable}\n", 1
            )
        written = files / f"{stem}.yaml"
        written.write_text(text, encoding="utf-8")
        return written

    candidate = policy_file("candidate", _rules(inside.python, *hosts))
    boundary = policy_file("boundary", _rules(inside.python, *hosts))
    honest = _proved(candidate, boundary, "--output", "json")
    answer = (honest.stdout.strip() or honest.stderr.strip())[-600:]
    print(
        f"item 10: the policy the backend will generate, against its boundary:"
        f" exit {honest.returncode}: {answer}"
    )
    assert honest.returncode == 0 and '"within_boundary"' in answer, (honest.returncode, answer)
    # Widened two ways. One more host is more than the boundary allows, and the prover says so.
    # A listed path made writable is one it will not rule on at all: a write path is contained
    # only where the boundary has that same path writable (0.1.11). Either way it does not pass.
    for label, widened, code, verdict in (
        (
            "with a second host",
            policy_file("second-host", _rules(inside.python, *hosts, ("example.com", 443))),
            1,
            "exceeds_boundary",
        ),
        (
            "with /etc writable",
            policy_file("writable", _rules(inside.python, *hosts), ("/etc",)),
            3,
            "unsupported",
        ),
    ):
        caught = _proved(widened, boundary)
        answer = (caught.stdout.strip() or caught.stderr.strip())[-400:]
        print(f"item 10: the same policy {label}: exit {caught.returncode}: {answer}")
        assert caught.returncode == code and verdict in answer, (caught.returncode, answer)
