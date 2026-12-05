"""What the Docker isolation tests do with an isolation failure, checked without Docker.

``test_eval_docker_egress_docker.py`` needs a Docker host and is deselected by default. One
thing about it has to hold on every host, and so is checked here: when one trial's container
does reach another trial's gateway, that test ends in a failure.

It used to reach for the host's firewall rule first. On a host where that rule cannot be set,
which is any host without iptables or without the right to change it, it skipped there: a trial
that got into another trial's network was reported as nothing to see.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import test_eval_docker_egress_docker as egress_docker

_IMAGE = "python@sha256:" + "0" * 64
# What the second trial's container reports on a host with no wall between two trials:
# its own gateway, and the first trial's.
_REACHED = {
    "own_gateway": "reached",
    "public_ip": "unreachable: OSError: Network is unreachable",
    "public_dns": "unreachable: OSError: Network is unreachable",
    "other_gateway": "reached",
}


@contextmanager
def _a_trial_that_is_not_made(image: str, work: Path, name: str) -> Iterator[Any]:
    """A trial as the test reads it: two things off its handle, and no container."""
    yield SimpleNamespace(
        vars={"base_url": "http://172.18.0.3:8080"}, network_name="assay-eval-not-made"
    )


def _nothing_to_set_the_rule_with(monkeypatch: pytest.MonkeyPatch, *, iptables: bool) -> None:
    """A host where the rule cannot be set: iptables is not installed, or it is and this
    process is not root."""
    real_which = shutil.which

    def which(name: str) -> str | None:
        return "/sbin/iptables" if iptables and name == "iptables" else real_which(name)

    monkeypatch.setattr(shutil, "which", which)
    if iptables:

        def refused(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv, 1, "", "iptables v1.8.7: Permission denied (you must be root)"
            )

        monkeypatch.setattr(subprocess, "run", refused)


@pytest.mark.parametrize("iptables", [False, True], ids=["not installed", "not root"])
def test_a_trial_reaching_another_trials_gateway_is_a_failure_on_a_host_without_the_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, iptables: bool
) -> None:
    # The Docker, the two trials and what the second one's container saw are all put in
    # place here: it reached the first trial's gateway. Only the firewall is the host's own,
    # and it is one the rule cannot be set on.
    monkeypatch.setattr(egress_docker, "_image", lambda: _IMAGE)
    monkeypatch.setattr(egress_docker, "_trial", _a_trial_that_is_not_made)
    monkeypatch.setattr(egress_docker, "_subnet", lambda network: "172.18.0.0/16")
    monkeypatch.setattr(egress_docker, "_from_container", lambda *targets: dict(_REACHED))
    _nothing_to_set_the_rule_with(monkeypatch, iptables=iptables)
    with pytest.raises(pytest.fail.Exception, match="another trial's gateway"):
        try:
            egress_docker.test_one_trials_container_cannot_reach_another_trials_gateway(
                tmp_path, monkeypatch
            )
        except pytest.skip.Exception as skipped:
            pytest.fail(f"the test skipped instead of failing: {skipped}")
