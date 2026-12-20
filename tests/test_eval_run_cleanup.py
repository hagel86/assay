"""The cleanup before a resume: the leftover ``assay-eval-*`` containers and networks are
listed and removed by name, every call carrying the docker child's environment and the
cleanup timeout, and nothing a failed call says is allowed to stop the next."""

from __future__ import annotations

from typing import Any, cast

from assay.docker import ProcessRunner, docker_child_env
from assay.eval.run import _CLEANUP_TIMEOUT_SECONDS, cleanup_leftover_docker


def test_the_cleanup_lists_and_removes_by_name_with_env_and_timeout() -> None:
    held: list[Any] = []

    def fake(cmd: list[str], env: Any, timeout: Any) -> tuple[int, str, str]:
        held.append((list(cmd), env, timeout))
        if len(cmd) > 1 and cmd[1] == "ps":
            return 0, "abc123\ndef456\n", ""
        if len(cmd) > 2 and cmd[1] == "network" and cmd[2] == "ls":
            return 0, "net9\n", ""
        return 0, "", ""

    cleanup_leftover_docker(cast(ProcessRunner, fake))

    assert held[0][0] == ["docker", "ps", "-aq", "--filter", "name=assay-eval-"]
    removed = [cmd for cmd, _env, _timeout in held if cmd[1] == "rm"]
    assert removed == [["docker", "rm", "-f", "abc123"], ["docker", "rm", "-f", "def456"]]
    networks = [cmd for cmd, _env, _timeout in held if cmd[1:2] == ["network"]]
    assert networks[0] == ["docker", "network", "ls", "-q", "--filter", "name=assay-eval-"]
    assert networks[1] == ["docker", "network", "rm", "net9"]
    for _cmd, env, timeout in held:
        assert env == docker_child_env()
        assert timeout == _CLEANUP_TIMEOUT_SECONDS


def test_a_failed_removal_does_not_stop_the_next() -> None:
    """A removal that raises is absorbed: the next container, and the networks after,
    are still removed."""
    calls: list[list[str]] = []

    def flaky(cmd: list[str], env: Any, timeout: Any) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[1] == "rm" and cmd[-1] == "abc123":
            raise RuntimeError("docker vanished")
        if len(cmd) > 1 and cmd[1] == "ps":
            return 0, "abc123\ndef456\n", ""
        if len(cmd) > 2 and cmd[1] == "network" and cmd[2] == "ls":
            return 0, "net9\nnet10\n", ""
        return 0, "", ""

    cleanup_leftover_docker(cast(ProcessRunner, flaky))
    assert ["docker", "rm", "-f", "def456"] in calls
    assert ["docker", "network", "rm", "net9"] in calls
    assert ["docker", "network", "rm", "net10"] in calls


def test_a_failed_listing_does_not_stop_the_removals() -> None:
    calls: list[list[str]] = []

    def flaky(cmd: list[str], env: Any, timeout: Any) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if len(cmd) > 2 and cmd[1] == "network" and cmd[2] == "ls":
            raise RuntimeError("docker vanished mid-flight")
        if len(cmd) > 1 and cmd[1] == "ps":
            return 0, "abc123\n", ""
        return 0, "", ""

    cleanup_leftover_docker(cast(ProcessRunner, flaky))
    assert ["docker", "rm", "-f", "abc123"] in calls


def test_a_failed_listing_of_containers_does_not_stop_the_networks() -> None:
    calls: list[list[str]] = []

    def flaky(cmd: list[str], env: Any, timeout: Any) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if len(cmd) > 1 and cmd[1] == "ps":
            raise RuntimeError("docker vanished at the listing")
        if len(cmd) > 2 and cmd[1] == "network" and cmd[2] == "ls":
            return 0, "net9\n", ""
        return 0, "", ""

    cleanup_leftover_docker(cast(ProcessRunner, flaky))
    assert ["docker", "network", "ls", "-q", "--filter", "name=assay-eval-"] in calls
    assert ["docker", "network", "rm", "net9"] in calls


def test_a_failed_removal_of_one_network_does_not_stop_the_next() -> None:
    calls: list[list[str]] = []

    def flaky(cmd: list[str], env: Any, timeout: Any) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[1:3] == ["network", "rm"] and cmd[-1] == "net9":
            raise RuntimeError("docker vanished on the network")
        if len(cmd) > 1 and cmd[1] == "ps":
            return 0, "", ""
        if len(cmd) > 2 and cmd[1] == "network" and cmd[2] == "ls":
            return 0, "net9\nnet10\n", ""
        return 0, "", ""

    cleanup_leftover_docker(cast(ProcessRunner, flaky))
    assert ["docker", "network", "rm", "net10"] in calls
