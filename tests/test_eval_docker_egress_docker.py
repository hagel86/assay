"""Opt-in Docker integration tests for EV14c: the isolation of a trial with egress.

Deselected unless ``-m integration``, and skipped one by one, saying why, unless the host
has what they need:

- Docker, ``ASSAY_TEST_BASE_IMAGE``: a digest-pinned image with ``python3`` in it, as
  ``python@sha256:<digest>`` or as the bare digest.
- For every test that runs a trial, ``ASSAY_TEST_GATEWAY_IMAGE``: a digest-pinned stock Python
  image, which the gateway runs in its own container from.
- For the test of the host rule: ``iptables``, and the right to change it, which is root's or
  sudo's without a password. (The test of one trial against another's gateway tries the rule
  too, and needs neither: what it saw without it is what it reports.)
- For the test of the gateway container's DNS: a host closed to its containers, as one is
  with the line of ``docs/DOCKER-EGRESS.md`` 2.1 installed.
- For the real-harness check: ``ASSAY_TEST_HARNESS_BUNDLE``, ``ASSAY_TEST_HARNESS_COMMAND``,
  ``ASSAY_TEST_HARNESS_ENV``, ``ASSAY_TEST_MODEL`` and ``ASSAY_TEST_MODEL_TOKEN``.
- For the one request that leaves the host, with a token that is good for nothing:
  ``ASSAY_TEST_UPSTREAM_BASE_URL``. Without it that test skips and none leaves the host.

With ``ASSAY_TEST_MUST_RUN=1`` (``tests/conftest.py``) a test that skips fails the run. CI's
Docker job sets it: there everything above is to be had but a harness, and the real-harness
check and the opt-in request are left out by ``--deselect`` (``docs/DOCKER-EGRESS.md``, 3.4).

**Run on OrbStack (6 Dec 2026)**, with the gateway in its container: five pass and three
skip. A trial reaches its gateway and nothing else; one trial's container cannot reach another
trial's gateway; the agent's requests are answered as the gateway answers them; the CLI's run
goes through a real sandbox and its gateway end to end; the gateway container resolves its
provider's name. The second service of the host is refused there without any rule (the daemon
runs in a virtual machine, and the listener is not in it), so the host rule has nothing to
close; the real-harness check needs a harness, and the request to the provider a variable:
those three skip, and say why.

**On GitHub's ``ubuntu-latest`` runner (6 Dec 2026)**, in CI, with the line of
``docs/DOCKER-EGRESS.md`` 2.1 installed first: all pass but the real-harness check and the
opt-in request, the rule of one trial among them. What that run established is written up
there (section 5.3).

What the tests establish is written up in ``docs/DOCKER-EGRESS.md``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from conftest import copy_work_tree
from test_eval_smoke import _Judge, _repo, _seed

from assay import cli
from assay.catalog.records import RecordFilter
from assay.catalog.store import FileCatalog
from assay.eval import run as eval_run
from assay.eval.adapters.registry import adapter_for
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.sandbox.base import (
    CredentialBinding,
    EgressRule,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle
from assay.eval.sandbox.gateway_container import ContainerGateway
from assay.eval.store import EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.trial import TrialExecution, execute_trial
from assay.eval.types import EvalConfig, UpstreamSpec
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

pytestmark = pytest.mark.integration

_IMAGE_ENV = "ASSAY_TEST_BASE_IMAGE"
# The stock Python image the gateway runs in, pinned and pulled. Without it the tests skip.
_GATEWAY_IMAGE_ENV = "ASSAY_TEST_GATEWAY_IMAGE"
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_HOST = "api.anthropic.com"
_UPSTREAM = UpstreamSpec(credential="sub", base_url=f"https://{_HOST}", paths=("/v1/messages",))
# Seconds a container waits before it calls a connection impossible. A rule that drops a
# packet instead of refusing it makes the container wait out the whole time.
_WAIT = 5

_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_BINDING = CredentialBinding(
    name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(_HOST,), source_env=_TOKEN_ENV
)

# What a container tries, and what it reports. After its own gateway's URL it is given
# triples of (name, host, port) to try to connect to.
_TRY = f"""\
import json, socket, sys
from urllib.parse import urlsplit
def connect(host, port):
    socket.create_connection((host, int(port)), timeout={_WAIT}).close()
def lookup(host, port):
    socket.getaddrinfo(host, int(port))
def attempt(fn, *args):
    try:
        fn(*args)
        return "reached"
    except OSError as exc:
        return f"unreachable: {{type(exc).__name__}}: {{exc}}"
own = urlsplit(sys.argv[1])
out = {{"own_gateway": attempt(connect, own.hostname, own.port),
       "public_ip": attempt(connect, "1.1.1.1", 80),
       "public_dns": attempt(lookup, "api.anthropic.com", 443)}}
for name, host, port in zip(sys.argv[2::3], sys.argv[3::3], sys.argv[4::3]):
    out[name] = attempt(connect, host, port)
print(json.dumps(out))
"""


def _image() -> str:
    """The image the tests run in, or a skip that says what is missing."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed")
    image = os.environ.get(_IMAGE_ENV, "")
    if not image:
        pytest.skip(f"{_IMAGE_ENV} (a digest-pinned image with python3 in it) is not set")
    return image


def _docker(argv: Sequence[str], *, timeout: float = 180.0) -> str:
    """One docker CLI call to the end. Its failure is the test's, with what docker said."""
    done = subprocess.run(
        ["docker", *argv], capture_output=True, text=True, timeout=timeout, check=False
    )
    if done.returncode != 0:
        pytest.fail(f"docker {' '.join(argv[:3])} failed ({done.returncode}): {done.stderr[:400]}")
    return done.stdout


def _from_container(network: str, image: str, base_url: str, *targets: object) -> dict[str, str]:
    """What a throwaway container on ``network`` can reach, by name."""
    out = _docker(
        [
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            network,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--init",
            image,
            "python3",
            "-c",
            _TRY,
            base_url,
            *(str(target) for target in targets),
        ]
    )
    seen: dict[str, str] = json.loads(out)
    return seen


def _gateway_image() -> str:
    """The image the gateway runs in, or a skip that says what is missing."""
    image = os.environ.get(_GATEWAY_IMAGE_ENV, "")
    if not image:
        pytest.skip(f"{_GATEWAY_IMAGE_ENV} (a digest-pinned stock Python image) is not set")
    return image


@contextmanager
def _trial(image: str, work: Path, name: str) -> Iterator[DockerHandle]:
    """A sandbox exactly as a credentialed trial gets one, torn down afterwards."""
    work.mkdir(parents=True)
    backend = DockerBackend(upstreams=(_UPSTREAM,), gateway_image=_gateway_image())
    made = backend.create(
        SandboxSpec(
            name=name,
            image=image,
            work_tree=work,
            input_files={},
            bundle=None,
            env={},
            limits=_LIMITS,
            egress=(EgressRule(host=_HOST, port=443),),
            credentials=(_BINDING,),
            allowed_models=("m1",),
        )
    )
    assert isinstance(made, DockerHandle)
    try:
        yield made
    finally:
        backend.destroy(made)


def _bridge_and_port(handle: DockerHandle) -> tuple[str, int]:
    """Where the trial's gateway listens: its container's address on the trial's network."""
    target = urlsplit(handle.vars["base_url"])
    assert target.hostname is not None and target.port is not None
    return target.hostname, target.port


def _network(handle: DockerHandle) -> str:
    assert handle.network_name is not None
    return handle.network_name


def _subnet(network: str) -> str:
    return _docker(
        ["network", "inspect", "--format", "{{(index .IPAM.Config 0).Subnet}}", network]
    ).strip()


def _host_address(network: str) -> str:
    """The host's own address on ``network``: its bridge's, which is where the host's services
    are. Asked of docker as the preflight probe asks it."""
    return _docker(
        ["network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", network]
    ).strip()


def _firewall(args: Sequence[str]) -> list[str]:
    """The call that changes the host's firewall: ``iptables`` by itself with root, and through
    ``sudo`` without a password otherwise, which is the right a CI runner's user has."""
    if os.geteuid() != 0 and shutil.which("sudo") is not None:
        return ["sudo", "-n", "iptables", *args]
    return ["iptables", *args]


def _iptables(args: Sequence[str], *, must: bool = True) -> None:
    """Change the host's firewall. Without the right to, the test skips and says so."""
    if shutil.which("iptables") is None:
        if must:
            pytest.skip("iptables is not installed: the host rule cannot be set here")
        return
    done = subprocess.run(_firewall(args), capture_output=True, text=True, timeout=30, check=False)
    if done.returncode != 0 and must:
        pytest.skip(f"cannot change the host's firewall (needs root): {done.stderr.strip()[:200]}")


@contextmanager
def _host_listener() -> Iterator[int]:
    """A second service of the host, on every interface, as the gateway is not.

    It takes every connection that reaches it and closes it. A listener that never
    accepted would fill its backlog with the first probe, and the next one would time
    out whatever the firewall does.
    """
    listener = socket.socket()
    listener.bind(("0.0.0.0", 0))
    listener.listen(16)
    listener.settimeout(0.2)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                reached, _ = listener.accept()
            except OSError:
                continue
            reached.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join(timeout=5)
        listener.close()


@contextmanager
def _host_rule(subnet: str, address: str, port: int, *, must: bool = True) -> Iterator[None]:
    """The INPUT rule of docs/DOCKER-EGRESS.md, for one trial.

    Its subnet may reach its own gateway's port and nothing else on the host. The gateway is
    a container now, which the subnet reaches without crossing the host's INPUT chain, so what
    the rule does is its DROP: everything else the subnet sends to the host. The ACCEPT line
    is as it was written for a gateway on the host, at the bridge address. It is taken away
    afterwards whatever happens.

    Where the rule cannot be set, a test that is about the rule (``must``, the default) skips
    and says why. One that only tries it, because what it saw does not wait on the rule, gives
    no skip: the rule is left unset and the test goes on.
    """
    chain = f"ASSAY-EVAL-TEST-{uuid.uuid4().hex[:8]}"
    _iptables(["-N", chain], must=must)
    try:
        _iptables(
            ["-A", chain, "-d", address, "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"],
            must=must,
        )
        _iptables(["-A", chain, "-j", "DROP"], must=must)
        _iptables(["-I", "INPUT", "1", "-s", subnet, "-j", chain], must=must)
        yield
    finally:
        _iptables(["-D", "INPUT", "-s", subnet, "-j", chain], must=False)
        _iptables(["-F", chain], must=False)
        _iptables(["-X", chain], must=False)


def test_a_trial_reaches_its_gateway_and_neither_a_public_ip_nor_a_public_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with _trial(image, tmp_path / "w", "ev14c-reach") as handle:
        seen = _from_container(_network(handle), image, handle.vars["base_url"])
    assert seen["own_gateway"] == "reached", seen
    # An internal network has no route out and no DNS: the rest of the world is absent.
    assert seen["public_ip"].startswith("unreachable"), seen
    assert seen["public_dns"].startswith("unreachable"), seen


def test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second service of the host, listening on every interface as the gateway does not.
    # Without the rule a trial's container reaches it through the bridge address, which is
    # the host. With the rule it does not, and the trial's own gateway is still reached.
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with _host_listener() as second_port, _trial(image, tmp_path / "w", "ev14c-rule") as handle:
        # The network's bridge address, which is the host. The gateway's address is not it: that
        # was the bridge's when the gateway ran on the host, and is another container's now. The
        # second service was asked there until 6 Dec 2026, refused by that container on every
        # host, and the test skipped everywhere.
        bridge = _host_address(_network(handle))
        gateway_port = _bridge_and_port(handle)[1]
        target = ("second_listener", bridge, second_port)

        def reach() -> dict[str, str]:
            return _from_container(_network(handle), image, handle.vars["base_url"], *target)

        without = reach()
        if without["second_listener"] != "reached":
            pytest.skip(
                "without any rule a trial's container cannot reach a service of this host, "
                f"so the rule has nothing left to close here. What the container saw: "
                f"{without['second_listener']}"
            )
        with _host_rule(_subnet(_network(handle)), bridge, gateway_port):
            with_rule = reach()
    assert with_rule["second_listener"].startswith("unreachable"), with_rule
    assert with_rule["own_gateway"] == "reached", with_rule
    assert with_rule["public_ip"].startswith("unreachable"), with_rule


def test_one_trials_container_cannot_reach_another_trials_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with (
        _trial(image, tmp_path / "a", "ev14c-first") as first,
        _trial(image, tmp_path / "b", "ev14c-second") as second,
    ):
        target = ("other_gateway", *_bridge_and_port(first))

        def from_the_second() -> dict[str, str]:
            return _from_container(_network(second), image, second.vars["base_url"], *target)

        without = from_the_second()
        if without["other_gateway"] == "reached":
            # Nothing stops it on this host as it is, and no rule for the second trial's
            # subnet can: another trial's gateway is a container, reached the way containers
            # on two networks reach each other, not through the host's INPUT chain. (When the
            # gateway was an address of the host, the second trial's rule did stop it, and it
            # is tried here still.) So this fails, as it should: it is the daemon that lets
            # one trial into another's network. The rule is only tried: that it cannot be set
            # on this host is no reason to skip, since what the container saw, it saw.
            with _host_rule(_subnet(_network(second)), *_bridge_and_port(second), must=False):
                with_rule = from_the_second()
            pytest.fail(
                "this host lets one trial reach another trial's gateway. With the host rule "
                f"for the second trial, where it could be set: {json.dumps(with_rule)}"
            )
        else:
            assert without["own_gateway"] == "reached", without


# ---- The gateway container's DNS, with the host closed to its containers ----------------


# Run in the gateway's container: the addresses its provider's name resolves to, or why none did.
_LOOKUP = """\
import json, socket, sys
try:
    print(json.dumps(sorted({answer[4][0] for answer in socket.getaddrinfo(sys.argv[1], 443)})))
except OSError as error:
    print(json.dumps({"failed": f"{type(error).__name__}: {error}"}))
"""


def test_with_the_host_closed_to_its_containers_the_gateway_container_still_resolves_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The one line a Linux host needs (docs/DOCKER-EGRESS.md, 2.1) drops every packet a Docker
    # bridge sends to the host. The gateway reaches its provider by name, so the line closes the
    # host and gives away nothing if the gateway's DNS survives it; if it does not, no request
    # of a trial's ever reaches a provider. Where the host is open to its containers no such
    # line is in place, and there is nothing here for the DNS to survive.
    image, _gateway = _image(), _gateway_image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    if not DockerBackend().probe_host_isolation(image):
        pytest.skip(
            "this host is open to its containers, so no rule closes it: nothing for the "
            "gateway's DNS to survive"
        )
    with _trial(image, tmp_path / "w", "ev14c-dns") as handle:
        assert isinstance(handle.gateway, ContainerGateway)
        said = _docker(
            [
                "exec",
                "--user",
                "65534:65534",
                handle.gateway.name,
                "python",
                "-P",
                "-s",
                "-B",
                "-c",
                _LOOKUP,
                _HOST,
            ]
        )
    seen = json.loads(said)

    assert "failed" not in seen, seen
    assert seen, seen
    assert all(ipaddress.ip_address(address) for address in seen), seen


# ---- The real harness, skipped unless all of it is configured ---------------------------


def _tiny_task(tmp_path: Path, image: str) -> tuple[TreeCache, EvalTask]:
    """A repository with one wrong function, and the test that shows it."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("def test_p2p():\n    assert True\n")
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    base_sha = ""
    for argv in (
        ["init", "--quiet"],
        ["add", "."],
        ["commit", "-q", "-m", "base"],
        ["rev-parse", "HEAD"],
    ):
        done = subprocess.run(
            ["git", "-C", str(repo), *argv], env=env, check=True, capture_output=True, text=True
        )
        if argv[0] == "rev-parse":
            base_sha = done.stdout.strip()
    with_tests = tmp_path / "with_tests"
    copy_work_tree(repo, with_tests)
    (with_tests / "tests" / "test_app.py").write_text(
        "from app import add\n\n\ndef test_f2p():\n    assert add(1, 2) == 3\n"
    )
    extracted = extract_patch(repo, with_tests)
    assert isinstance(extracted, Extracted)
    task = EvalTask(
        task_id="github:org/repo:1",
        content_hash="sha256:" + "1" * 64,
        source_id="src1",
        base_commit=base_sha,
        image=image,
        test_cmd=("pytest",),
        log_parser="pytest_json",
        problem_statement="Fix add(a, b) in app.py so that add(1, 2) == 3.\n",
        test_patch=extracted.patch,
        fail_to_pass=("tests/test_app.py::test_f2p",),
        pass_to_pass=("tests/test_app.py::test_p2p",),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )
    trees = TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(str(repo)))
    return trees, task


def _real_harness_config(tmp_path: Path) -> tuple[EvalConfig, str]:
    """The config of one arm on a real harness, and its token.

    Skips, naming what is missing, unless the harness and the token are configured:
    ``ASSAY_TEST_HARNESS_BUNDLE``, ``ASSAY_TEST_HARNESS_COMMAND`` (a JSON list),
    ``ASSAY_TEST_HARNESS_ENV`` (a JSON object of templates), ``ASSAY_TEST_MODEL`` and
    ``ASSAY_TEST_MODEL_TOKEN``. ``ASSAY_TEST_UPSTREAM_BASE_URL`` is optional.
    """
    given = {
        name: os.environ.get(name, "")
        for name in (
            "ASSAY_TEST_HARNESS_BUNDLE",
            "ASSAY_TEST_HARNESS_COMMAND",
            "ASSAY_TEST_HARNESS_ENV",
            "ASSAY_TEST_MODEL",
            _TOKEN_ENV,
        )
    }
    missing = [name for name, value in given.items() if not value]
    if missing:
        pytest.skip(
            "the real-harness check needs, and does not have: "
            + ", ".join(missing)
            + " (the command is a JSON list, the env a JSON object of templates)"
        )
    token = given[_TOKEN_ENV]
    base_url = os.environ.get("ASSAY_TEST_UPSTREAM_BASE_URL", _UPSTREAM.base_url)
    upstream_host = urlsplit(base_url).hostname
    assert upstream_host is not None
    config = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{tmp_path / 'cat'}",
            "workdir": str(tmp_path / "work"),
            "budget": {
                "max_trials": 1,
                "max_wall_hours": 1,
                "max_tokens": 50_000_000,
                "max_tokens_per_trial": 5_000_000,
            },
            "harnesses": {
                "cc": {
                    "adapter": "cli",
                    "bundle": given["ASSAY_TEST_HARNESS_BUNDLE"],
                    "command": json.loads(given["ASSAY_TEST_HARNESS_COMMAND"]),
                    "stdin": "prompt",
                    "env": json.loads(given["ASSAY_TEST_HARNESS_ENV"]),
                    "usage": "none",
                }
            },
            "arms": [
                {
                    "id": "cc",
                    "harness": "cc",
                    "model": given["ASSAY_TEST_MODEL"],
                    "credential": "sub",
                }
            ],
            "credentials": {
                "sub": {
                    "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                    "hosts": [upstream_host],
                    "source_env": _TOKEN_ENV,
                }
            },
            "gateway": {
                "upstreams": [
                    {"credential": "sub", "base_url": base_url, "paths": ["/v1/messages"]}
                ]
            },
        }
    )
    return config, token


def test_the_real_harness_through_the_gateway(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # One tiny task, through a real harness and a real gateway to the real provider. It
    # shows what the gateway saw, for the "could not verify" list of 5.3.1 in the document.
    image = _image()
    config, token = _real_harness_config(tmp_path)
    trees, task = _tiny_task(tmp_path, image)
    backend = DockerBackend(upstreams=config.gateway.upstreams, gateway_image=_gateway_image())

    # A run refuses to start unless the probe passes. So does this.
    if not backend.probe_host_isolation(image):
        pytest.fail("the preflight probe fails on this host: a container reached the host")

    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        execution = execute_trial(
            EvalTrial(
                trial_id="ev14c-real",
                run_id="ev14c",
                arm_id="cc",
                task_id=task.task_id,
                epoch=0,
                status="running",
            ),
            task,
            config.arms[0],
            adapter_for(config.harness_by_name("cc")),
            backend,
            trees,
            Grader(FakeTestRunner([(0, "{}")])),
            config,
            workdir=tmp_path / "work",
            infra_max_attempts=1,
        )

    # The trial ends without an agent having run if the sandbox could not be made. That is not
    # the harness ignoring the gateway, and it must not be reported as that.
    if execution.outcome is Outcome.INFRA_ERROR:
        pytest.fail(f"the trial never ran: {execution.error_code}: {execution.agent_log or ''}")

    requests = [
        record.getMessage()
        for record in caplog.records
        if record.name == "assay.eval.gateway" and " request " in record.getMessage()
    ]
    print(
        "\nEV14c real-harness check:",
        json.dumps(
            {
                "outcome": f"{execution.outcome.value}/{execution.error_code}",
                "agent_exit_code": execution.agent_exit_code,
                "patch_produced": bool((execution.patch_text or "").strip()),
                "egress_denied": execution.egress_denied,
                "provider_signal": execution.provider_signal,
                "requests": requests,
            },
            indent=2,
        ),
    )

    # What the gateway saw is what this check is about.
    assert requests, "the gateway saw no request: the harness did not use it"
    assert any("status=200" in line for line in requests), requests
    models = {found for line in requests for found in re.findall(r"\bmodel=(\S+)", line)}
    assert models - {config.arms[0].model, "-"} == set(), models
    paths = {found for line in requests for found in re.findall(r"\bpath=(\S+)", line)}
    assert paths <= {"/v1/messages"}, paths

    # And nothing that was kept holds the token.
    kept = "\n".join(part for part in (execution.agent_log, execution.patch_text) if part)
    assert token not in kept
    assert token not in caplog.text


# ---- The agent's requests to the gateway in its container, on any Docker host ------------


# A fake agent, as a harness bundle: Python that asks the trial's gateway as a harness would and
# says what it answered, then fixes the task. Told to, it asks the upstream too and stops there.
_ASKS = """\
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


def ask(bearer, model):
    body = json.dumps(
        {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    request = urllib.request.Request(
        os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages",
        data=body,
        headers={
            "Authorization": "Bearer " + bearer,
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as answered:
            return answered.status, answered.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


credential = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
status, body = ask("not-the-placeholder", os.environ["ASSAY_MODEL"])
print("wrong bearer:", status, body[:160])
status, body = ask(credential, "no-such-model")
print("another model:", status, body[:160])
if os.environ.get("ASSAY_ASK_UPSTREAM"):
    status, body = ask(credential, os.environ["ASSAY_MODEL"])
    print("asked upstream:", status, body[:160])
    sys.exit(0)
pathlib.Path("/work/app.py").write_text("def add(a, b):\\n    return a + b\\n")
"""
_MADE_UP_ENV = "ASSAY_EVAL_MADE_UP_TOKEN"
_MADE_UP = "sk-ant-oat01-not-a-real-token-000000000000"
# Opt-in: where to send the one request that leaves the host, with the made-up token.
_UPSTREAM_ENV = "ASSAY_TEST_UPSTREAM_BASE_URL"
_PASS_LOG = json.dumps(
    {
        "exitcode": 0,
        "tests": [
            {"nodeid": "tests/test_app.py::test_f2p", "outcome": "passed"},
            {"nodeid": "tests/test_app.py::test_p2p", "outcome": "passed"},
        ],
        "summary": {"total": 2},
    }
)


def _asks_config(
    tmp_path: Path, gateway_image: str, *, base_url: str = _UPSTREAM.base_url, **harness: str
) -> EvalConfig:
    """One credentialed arm on the fake agent in its bundle, and the gateway it goes through."""
    return parse_eval_config(_asks_document(tmp_path, gateway_image, base_url, harness))


def _asks_document(
    tmp_path: Path, gateway_image: str, base_url: str, harness: Mapping[str, str]
) -> dict[str, object]:
    """The config of one credentialed arm on the fake agent, as the CLI is given it."""
    bundle = tmp_path / "harness"
    bundle.mkdir(exist_ok=True)
    (bundle / "asks.py").write_text(_ASKS, encoding="utf-8")
    host = urlsplit(base_url).hostname or ""
    return {
        "schema_version": 1,
        "catalog": f"file://{tmp_path / 'cat'}",
        "workdir": str(tmp_path / "work"),
        "epochs": 1,
        "budget": {
            "max_trials": 20,
            "max_wall_hours": 1,
            "max_tokens": 1_000_000,
            "max_tokens_per_trial": 100_000,
        },
        "harnesses": {
            "asks": {
                "adapter": "cli",
                "bundle": str(bundle),
                "command": ["python3", "/opt/harness/asks.py"],
                "stdin": "none",
                "env": {
                    "ANTHROPIC_BASE_URL": "{base_url}",
                    "CLAUDE_CODE_OAUTH_TOKEN": "{credential}",
                    "ASSAY_MODEL": "{model}",
                    **harness,
                },
            }
        },
        "arms": [
            {"id": "asks", "harness": "asks", "model": "claude-sonnet-4-5", "credential": "sub"}
        ],
        "credentials": {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": [host],
                "source_env": _MADE_UP_ENV,
            }
        },
        "gateway": {
            "upstreams": [{"credential": "sub", "base_url": base_url, "paths": ["/v1/messages"]}]
        },
        "sandbox": {"gateway_image": gateway_image},
    }


def _asked(
    tmp_path: Path,
    task: EvalTask,
    config: EvalConfig,
    gateway_image: str,
    caplog: pytest.LogCaptureFixture,
) -> tuple[TrialExecution, list[str]]:
    """One trial of the fake agent through the gateway in its container: what it came to, and
    what the gateway says it was asked."""
    arm = config.arms[0]
    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        execution = execute_trial(
            EvalTrial(
                trial_id="ev14b-asks",
                run_id="ev14b",
                arm_id=arm.id,
                task_id=task.task_id,
                epoch=0,
                status="running",
            ),
            task,
            arm,
            adapter_for(config.harness_by_name(arm.harness)),
            DockerBackend(upstreams=config.gateway.upstreams, gateway_image=gateway_image),
            TreeCache(
                tmp_path / "trees", provider_for=lambda _: SourceTarget(str(tmp_path / "repo"))
            ),
            Grader(FakeTestRunner([(0, _PASS_LOG)])),
            config,
            workdir=tmp_path / "trial",
            infra_max_attempts=1,
            secrets=(_MADE_UP,),
        )
    requests = [
        record.getMessage()
        for record in caplog.records
        if record.name == "assay.eval.gateway" and " request " in record.getMessage()
    ]
    return execution, requests


def _ran(execution: TrialExecution) -> str:
    """What the agent said. If the trial never ran, the assertions that read it fail on it."""
    return (execution.agent_stdout or "") + (execution.agent_stderr or "")


def test_the_agent_s_requests_reach_the_gateway_in_its_container_and_are_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    image, gateway = _image(), _gateway_image()
    monkeypatch.setenv(_MADE_UP_ENV, _MADE_UP)
    _, task = _tiny_task(tmp_path, image)
    config = _asks_config(tmp_path, gateway)
    execution, requests = _asked(tmp_path, task, config, gateway, caplog)
    said = _ran(execution)
    # The gateway's own answers, before anything leaves the trial's network: a bearer that is
    # not the trial's placeholder is refused, and so is a model the arm did not allow.
    assert "wrong bearer: 401" in said, said
    assert "another model: 403" in said, said
    # What the gateway says it was asked, in order: the bearer it refused names no model, the
    # model it refused is named, and nothing was forwarded.
    assert [line.split(" ", 1)[1] for line in requests] == [
        "request method=POST path=/v1/messages status=401 model=- tokens=-",
        "request method=POST path=/v1/messages status=403 model=no-such-model tokens=-",
    ], requests
    # Neither is the provider rejecting the credential, and the trial went on to its fix.
    assert execution.provider_signal != "credential_rejected"
    assert execution.outcome is Outcome.PASSED, (execution.outcome, execution.error_code)
    # And the token is nowhere that was kept.
    kept = said + caplog.text + (execution.patch_text or "") + (execution.agent_log or "")
    assert _MADE_UP not in kept


def test_a_request_with_the_placeholder_is_sent_upstream_and_the_upstream_s_refusal_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Opt-in: one request leaves the host, to a real provider, with a token that is good for
    # nothing. What comes back is the provider's own refusal of it.
    base_url = os.environ.get(_UPSTREAM_ENV, "")
    if not base_url:
        pytest.skip(
            f"{_UPSTREAM_ENV} (where to send the one request that leaves the host) is not set"
        )
    image, gateway = _image(), _gateway_image()
    monkeypatch.setenv(_MADE_UP_ENV, _MADE_UP)
    _, task = _tiny_task(tmp_path, image)
    config = _asks_config(tmp_path, gateway, base_url=base_url, ASSAY_ASK_UPSTREAM="1")
    execution, requests = _asked(tmp_path, task, config, gateway, caplog)
    said = _ran(execution)
    assert "asked upstream: 401" in said, said
    # The third request was forwarded: it is the one the gateway names the model of.
    (forwarded,) = [line for line in requests if "model=claude-sonnet-4-5" in line]
    assert "status=401" in forwarded, requests
    # The provider refused the credential: the trial is not the agent's doing, and a run stops.
    assert (execution.outcome, execution.error_code) == (Outcome.INFRA_ERROR, "credential_rejected")
    assert _MADE_UP not in said + caplog.text


def test_eval_run_from_the_cli_goes_through_a_real_sandbox_and_its_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `assay eval run`, `status` and `report` on a real Docker host: the config from a file, the
    # sandbox and its gateway as the registry makes them, the preflight probe asked. The trees
    # and the judge are given, as a checkout with no collector configured would give them.
    image, gateway = _image(), _gateway_image()
    monkeypatch.setenv(_MADE_UP_ENV, _MADE_UP)
    repo, base_sha, test_patch, gold_patch = _repo(tmp_path)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed(cat, base_sha, test_patch, gold_patch)
        # The catalog keeps the bare digest, however the variable names the image: it has no
        # room for a repository's name, which a Dockerfile's FROM needs.
        for record in cat.list_records(RecordFilter()):
            cat.upsert_record(
                replace(
                    record,
                    environment=replace(record.environment, image_digest=image.rpartition("@")[2]),
                )
            )
    document = _asks_document(tmp_path, gateway, _UPSTREAM.base_url, {})
    document["tasks"] = {"ids": ["github:org/repo:1"]}
    path = tmp_path / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setattr(
        eval_run,
        "_CLI_TREES_FACTORY",
        lambda c: TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(repo)),
    )
    monkeypatch.setattr(eval_run, "_CLI_GRADER_FACTORY", lambda c: Grader(_Judge()))

    assert cli.main(["eval", "run", "--config", str(path)]) == 0
    said = capsys.readouterr().out
    (run_id,) = re.findall(r"run_id: (\S+)", said)
    assert "status: finished" in said and "backend: docker" in said, said

    assert cli.main(["eval", "status", run_id, "--config", str(path)]) == 0
    said = capsys.readouterr().out
    assert "passed: 1" in said and "egress_denied: 2" in said, said
    # The two the gateway refused itself, by why.
    assert "bad_credential x1" in said and "model_not_allowed x1" in said, said

    assert cli.main(["eval", "report", run_id, "--config", str(path)]) == 0
    said = capsys.readouterr().out
    assert "pass@1: 100.0%" in said, said
    assert _MADE_UP not in said
