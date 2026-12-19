"""What the backend runs inside a sandbox, and how what comes back is read (EV19).

Nothing here talks to a gateway. The scripts are what the backend sends in with ``sandbox
exec``, the archive is what it sends in with ``sandbox upload``, and the two readings are of
what the sandbox's log and its commands say.
"""

from __future__ import annotations

import io
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from assay.eval.sandbox.base import EgressDenial, SandboxError, SandboxLimits, SandboxSpec
from assay.eval.sandbox.openshell_inside import (
    ERR_FILE,
    GROUPS_LINE,
    HELPER_MARK,
    KILL_LEFT,
    KILLED_LINE,
    LIST,
    OUT_FILE,
    PLACEHOLDER_LINE,
    RUN,
    SAID,
    SETTLE,
    TREE,
    TREE_HELD,
    VARIABLE_NAME,
    denials_in,
    pack,
)

_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_DIGEST = "sha256:" + "a" * 64


def _spec(work: Path, **what: Any) -> SandboxSpec:
    work.mkdir(parents=True, exist_ok=True)
    base: dict[str, Any] = {
        "name": "t1",
        "image": _DIGEST,
        "work_tree": work,
        "input_files": {},
        "bundle": None,
        "env": {},
        "limits": _LIMITS,
    }
    return SandboxSpec(**{**base, **what})


def _members(archive: bytes) -> dict[str, tuple[bytes, int]]:
    """What an archive holds, by member: its bytes and its mode."""
    out: dict[str, tuple[bytes, int]] = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            source = tar.extractfile(member)
            out[member.name] = (source.read() if source else b"", member.mode)
    return out


def _archive(members: list[tarfile.TarInfo]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for member in members:
            tar.addfile(member)
    return out.getvalue()


# --- The scripts -----------------------------------------------------------------------------


def test_nothing_but_a_variable_s_name_goes_into_a_script() -> None:
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "_a1"):
        assert VARIABLE_NAME.fullmatch(name)
    for name in ("A; rm -rf /", "A B", "$(id)", ""):
        assert not VARIABLE_NAME.fullmatch(name)


def test_each_script_of_the_backend_s_names_itself_and_says_what_it_has_to_say() -> None:
    # A double tells the backend's commands from the agent's by their first line.
    for script, what in (
        (SETTLE, "settle"),
        (TREE, "tree"),
        (TREE_HELD, "tree-held"),
        (LIST, "list"),
        (KILL_LEFT, "kill-left"),
        (RUN, "run"),
        (SAID, "said"),
    ):
        assert script.splitlines()[0] == f"{HELPER_MARK}{what}"
    # The archive is unpacked where its members say they go, and the credential's variable is
    # the second argument. No bashism, since `sh` in a task image is dash. The shell changes
    # to the root: given `-C /`, tar opens the root, which a sandbox refuses (the gateway,
    # 5 Dec 2026).
    assert 'cd / && tar -xf "$1" || exit' in SETTLE
    assert "-C /" not in SETTLE
    assert 'eval "held=\\${$2}"' in SETTLE
    assert f"printf '{PLACEHOLDER_LINE}%s\\n' \"$held\"" in SETTLE
    # Every process group in the sandbox, one to a line, then on one line of its own.
    assert "for d in /proc/[0-9]*; do" in SETTLE and f'echo "{GROUPS_LINE}$(' in SETTLE
    # The tree comes back on stdout, as the command `tar` writes it.
    assert "tar -cf - -C /work ." in TREE
    # The groups it reports are the sandbox's own, without the settle command's: that one is
    # gone before anything is killed, and a busy command takes its number again.
    assert '[ "$3" = "$own" ] && continue' in SETTLE
    # Every process outside the groups it is given and its own is killed, one pid at a time.
    assert 'kill -9 "$p"' in KILL_LEFT and f'echo "{KILLED_LINE}"' in KILL_LEFT
    # The agent's command: under a bound on how big one file may be, with what it writes kept
    # in two files that are removed first, and printed once it has ended with its exit code.
    # No bashism.
    assert 'ulimit -f "$1"\nshift\n' in RUN
    assert f"rm -f {OUT_FILE} {ERR_FILE}" in RUN
    assert (
        f'"$@" > {OUT_FILE} 2> {ERR_FILE}\ncode=$?\ncat {OUT_FILE}\ncat {ERR_FILE} >&2\nexit $code'
        in RUN
    )
    # What a file the run keeps holds.
    assert 'cat "$1"' in SAID


# --- The archive ------------------------------------------------------------------------------


def test_a_bundle_that_is_no_directory_on_the_host_fails_the_packing_and_is_named(
    tmp_path: Path,
) -> None:
    # A file where the bundle's directory is to be: nothing is written, and the packing says
    # which of the two it was.
    archive = tmp_path / "tree.tar"
    (tmp_path / "bundle").write_text("a file\n", encoding="utf-8")

    with pytest.raises(SandboxError) as raised:
        pack(archive, _spec(tmp_path / "tree", bundle=tmp_path / "bundle"))

    assert str(raised.value) == f"the bundle is not a directory on this host: {tmp_path / 'bundle'}"
    assert not archive.exists()


def test_each_path_of_the_bundle_is_one_member_of_the_archive_once(tmp_path: Path) -> None:
    # Each path is added by itself: a directory as a directory, and what is under it by its
    # own path, not once more under the directory's.
    work = tmp_path / "tree"
    work.mkdir()
    (work / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    bundle = tmp_path / "bundle"
    (bundle / "bin" / "lib").mkdir(parents=True)
    for name in ("README", "bin/agent", "bin/lib/one.js", "bin/lib/two.js"):
        (bundle / name).write_text("x\n", encoding="utf-8")
    archive = tmp_path / "tree.tar"

    pack(archive, _spec(work, bundle=bundle))

    with tarfile.open(archive) as tar:
        names = [member.name for member in tar.getmembers()]
    assert sorted(names) == [
        "opt/harness/README",
        "opt/harness/bin",
        "opt/harness/bin/agent",
        "opt/harness/bin/lib",
        "opt/harness/bin/lib/one.js",
        "opt/harness/bin/lib/two.js",
        "work/run.sh",
    ]


def test_one_archive_holds_the_tree_the_inputs_and_the_bundle_each_where_it_goes(
    tmp_path: Path,
) -> None:
    work = tmp_path / "tree"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "mod.py").write_text("x = 1\n")
    (work / "run.sh").write_text("#!/bin/sh\n")
    (work / "run.sh").chmod(0o755)
    bundle = tmp_path / "bundle"
    (bundle / "bin").mkdir(parents=True)
    (bundle / "bin" / "agent").write_text("#!/bin/sh\n")
    (bundle / "bin" / "agent").chmod(0o755)
    archive = tmp_path / "tree.tar"
    pack(archive, _spec(work, input_files={"prompt.txt": b"do it\n"}, bundle=bundle))

    held = _members(archive.read_bytes())
    # Unpacked at the root, each lands where the Docker backend mounts it. The three
    # directories themselves are the image's: a command in the sandbox cannot change them.
    assert sorted(held) == [
        "assay/in/prompt.txt",
        "opt/harness/bin",
        "opt/harness/bin/agent",
        "work/pkg",
        "work/pkg/mod.py",
        "work/run.sh",
    ]
    assert held["work/pkg/mod.py"] == (b"x = 1\n", 0o644)
    assert held["assay/in/prompt.txt"] == (b"do it\n", 0o644)
    # What may be run there may be run here: the mode is kept.
    assert held["work/run.sh"][1] & 0o111 and held["opt/harness/bin/agent"][1] & 0o111


def test_the_archive_keeps_a_link_and_an_empty_directory(tmp_path: Path) -> None:
    work = tmp_path / "tree"
    (work / "empty").mkdir(parents=True)
    (work / "target").write_text("target\n")
    (work / "link").symlink_to("target")
    archive = tmp_path / "tree.tar"
    pack(archive, _spec(work))
    with tarfile.open(archive) as tar:
        by_name = {member.name: member for member in tar.getmembers()}
    assert by_name["work/empty"].isdir()
    assert by_name["work/link"].issym() and by_name["work/link"].linkname == "target"


def test_an_input_file_that_would_not_stay_in_its_directory_is_refused_before_anything_is_made(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "tree.tar"
    for name in ("../x", "/etc/x", ""):
        with pytest.raises(SandboxError, match="unsafe input file path"):
            pack(archive, _spec(tmp_path / "tree", input_files={name: b"x"}))
    assert not archive.exists()


# --- The denials ------------------------------------------------------------------------------

_LOG = (
    "\n".join(
        [
            "[1796453081.426] [sandbox] [OCSF ] [ocsf] NET:REFUSE [MED] DENIED example.com"
            " [reason:policy_dns_ineligible]",
            "[1796453081.426] [sandbox] [OCSF ] [ocsf] CONFIG:OBSERVATION [INFO] Policy DNS staged"
            " unapproved name example.com synthetic=198.18.0.2 for TCP policy review",
            "[1796453081.427] [sandbox] [WARN ] [openshell_supervisor_network::proxy] Denied staged"
            " transparent connection destination=198.18.0.2:443 reason=network connections not"
            " allowed by policy",
            "[1796453081.427] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
            " /usr/local/bin/python3.12(111) -> example.com:443"
            " [reason:transparent_tcp_policy_denied]",
            "[1796453090.100] [sandbox] [OCSF ] [ocsf] NET:OPEN [INFO] ALLOWED"
            " /usr/bin/curl(64) -> api.anthropic.com:443",
            "[1796453095.002] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
            " /usr/bin/curl(64) -> httpbin.org:443 [policy:- engine:opa]",
        ]
    )
    + "\n"
)


def test_the_log_s_denied_connections_are_read_from_among_its_other_lines() -> None:
    # Lines as the gateway logged them on 5 Dec 2026. A refused name has no port and no
    # binary; a reason may be absent; a policy tag may be there; what was allowed is not a
    # denial. The binary is the one the log names, every link in its path resolved.
    when = datetime.fromtimestamp(1796453081.426, tz=UTC)
    later = datetime.fromtimestamp(1796453081.427, tz=UTC)
    last = datetime.fromtimestamp(1796453095.002, tz=UTC)
    assert denials_in(_LOG) == (
        EgressDenial(when, "example.com", 0, "policy_dns_ineligible"),
        EgressDenial(
            later, "example.com", 443, "transparent_tcp_policy_denied", "/usr/local/bin/python3.12"
        ),
        EgressDenial(last, "httpbin.org", 443, "", "/usr/bin/curl"),
    )
    assert denials_in("") == ()


def test_a_line_that_is_not_the_sandbox_s_own_denial_is_not_read_as_one() -> None:
    for line in (
        "NET:OPEN [MED] DENIED /bin/curl(1) -> example.com:443",  # no time
        "[1.0] [gateway] [OCSF ] [ocsf] NET:OPEN [MED] DENIED /bin/curl(1) -> example.com:443",
    ):
        assert denials_in(line) == ()


def test_what_the_log_says_before_a_denial_is_passed_over_and_the_denial_read() -> None:
    # The log holds more than denials, and its first line is rarely one; a line in the form of
    # one whose time is no time a clock keeps is passed over as a line of another kind is.
    when = datetime.fromtimestamp(1796453081.426, tz=UTC)
    denial = (
        "[1796453081.426] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED example.com"
        " [reason:policy_dns_ineligible]"
    )
    said = EgressDenial(when, "example.com", 0, "policy_dns_ineligible")

    assert denials_in("sandbox started\n" + denial + "\nstill running\n" + denial) == (said, said)
    no_time = denial.replace("1796453081.426", "9" * 400)
    assert denials_in(no_time + "\n" + denial + "\n" + no_time) == (said,)
