"""How the Docker egress tests change the host's firewall, on scripts that change nothing.

The test of the host rule (``tests/test_eval_docker_egress_docker.py``) needs the right to
change the firewall. It is not root where that right is usual, on a CI runner, and has it
through ``sudo`` without a password.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from test_eval_docker_egress_docker import _iptables

_CALLS = "ASSAY_TEST_FIREWALL_CALLS"
# What `iptables`, and `sudo`, are on the PATH of these tests: a note of what was asked.
_RECORDER = """\
#!/bin/sh
echo "$0 $*" >> "$ASSAY_TEST_FIREWALL_CALLS"
"""


def _recording(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """`sudo` and `iptables` on the PATH that write down their arguments. The file they do."""
    bin = tmp_path / "bin"
    bin.mkdir()
    for name in ("sudo", "iptables"):
        (bin / name).write_text(_RECORDER, encoding="utf-8")
        (bin / name).chmod(0o755)
    calls = tmp_path / "calls"
    monkeypatch.setenv("PATH", str(bin))
    monkeypatch.setenv(_CALLS, str(calls))
    return calls


def test_where_the_user_is_not_root_the_firewall_is_changed_through_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Asking iptables directly, the test of the host rule skipped on every runner, where the
    # user has the right through sudo and is not root: "cannot change the host's firewall
    # (needs root)".
    calls = _recording(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    _iptables(["-S", "INPUT"])

    (asked,) = calls.read_text(encoding="utf-8").splitlines()
    assert asked.endswith("/sudo -n iptables -S INPUT"), asked


def test_where_the_user_is_root_the_firewall_is_changed_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _recording(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    _iptables(["-S", "INPUT"])

    (asked,) = calls.read_text(encoding="utf-8").splitlines()
    assert asked.endswith("/iptables -S INPUT"), asked


def test_where_the_user_has_the_right_neither_way_the_test_skips_and_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _recording(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    # No sudo to go through, and an iptables that is refused.
    (tmp_path / "bin" / "sudo").unlink()
    (tmp_path / "bin" / "iptables").write_text('#!/bin/sh\necho "Permission denied" >&2\nexit 4\n')
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "sudo" else f"/bin/{name}")

    with pytest.raises(pytest.skip.Exception, match="needs root"):
        _iptables(["-S", "INPUT"])

    assert not calls.exists()
