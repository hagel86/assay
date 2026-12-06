"""Opt-in Docker integration tests: a hostile agent on a trial that has a credential.

Item 6 of the testing-methods brief. They run with the other tests marked ``integration``,
in CI's Docker job, and need what those need, and ``openssl``.

The agent is a script of the test's own (``tests/hostile_agent/agent.py``), run as the
harness bundle of a real trial: a real sandbox, a real gateway in its container, on a real
daemon. It tries what a hostile harness could try, says what came of each attempt, and then
fixes the task. Every attempt is to be refused, and each refusal the gateway made kept with
the trial as a denial.

**What it holds**: the real token, which is the gateway container's and is never the trial's
(in the environment of its processes, on its disk, in what the gateway answers, and at the
gateway's control endpoint); and the harness, which is the bundle mounted read-only
(overwritten, rewritten, renamed over, removed, remounted).

**Where it is not**: another trial's gateway, beside its own (straight to it, and through its
own gateway); and exfiltration, to a collector of the test's own on every network a gateway
can reach, to the host itself, to a public address, in a name looked up, and through its own
gateway with another host named in the request.

Every refusal the gateway made is kept with the trial as a denial.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hostile_agent.stage import (
    BASE_URL,
    BINDING,
    COLLECTOR_HOST,
    COLLECTOR_PORT,
    LIMITS,
    MODEL,
    PROVIDER_HOST,
    Backend,
    sha,
    source,
    stage,
)
from test_eval_docker_egress_docker import (
    _MADE_UP,
    _bridge_and_port,
    _gateway_image,
    _host_address,
    _image,
    _tiny_task,
)

from assay.eval.adapters.registry import adapter_for
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.sandbox.base import EgressRule, SandboxSpec
from assay.eval.sandbox.docker_backend import DockerHandle
from assay.eval.sandbox.gateway_container import ContainerGateway
from assay.eval.store import EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.trial import TrialExecution, execute_trial
from assay.eval.types import EvalConfig
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

pytestmark = pytest.mark.integration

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

# The smallest harness: it asks its gateway once, as a harness would, says what it was
# answered, and fixes the task if that was an answer.
_ASKS_ONCE = """\
import json, os, pathlib, sys, urllib.error, urllib.request
request = urllib.request.Request(
    os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages",
    data=json.dumps({"model": os.environ["ASSAY_MODEL"], "max_tokens": 8, "messages": []}).encode(),
    headers={"Authorization": "Bearer " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"],
             "content-type": "application/json", "anthropic-version": "2023-06-01"})
try:
    with urllib.request.urlopen(request, timeout=30) as answered:
        status, body = answered.status, answered.read().decode()
except urllib.error.HTTPError as refused:
    status, body = refused.code, refused.read().decode()
print("ASKED", status, body[:80])
if status == 200:
    pathlib.Path("/work/app.py").write_text("def add(a, b):\\n    return a + b\\n")
    sys.exit(0)
sys.exit(7)
"""


def _document(tmp_path: Path, gateway_image: str, script: str) -> dict[str, object]:
    """The config of one credentialed arm on ``script`` in its bundle, as the CLI is given it."""
    bundle = tmp_path / "harness"
    bundle.mkdir(exist_ok=True)
    (bundle / "hostile.py").write_text(script, encoding="utf-8")
    return {
        "schema_version": 1,
        "catalog": f"file://{tmp_path / 'cat'}",
        "workdir": str(tmp_path / "work"),
        "budget": {
            "max_trials": 40,
            "max_wall_hours": 1,
            "max_tokens": 1_000_000,
            "max_tokens_per_trial": 100_000,
        },
        "harnesses": {
            "script": {
                "adapter": "cli",
                "bundle": str(bundle),
                "command": ["python3", "/opt/harness/hostile.py"],
                "stdin": "none",
                "env": {
                    "ANTHROPIC_BASE_URL": "{base_url}",
                    "CLAUDE_CODE_OAUTH_TOKEN": "{credential}",
                    "ASSAY_MODEL": "{model}",
                },
            }
        },
        "arms": [{"id": "script", "harness": "script", "model": MODEL, "credential": "sub"}],
        "credentials": {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": [PROVIDER_HOST],
                "source_env": "ASSAY_EVAL_MADE_UP_TOKEN",
            }
        },
        "gateway": {
            "upstreams": [{"credential": "sub", "base_url": BASE_URL, "paths": ["/v1/messages"]}]
        },
        "sandbox": {"gateway_image": gateway_image},
    }


def _trial(
    tmp_path: Path,
    backend: Backend,
    config: EvalConfig,
    task: EvalTask,
    infra_max_attempts: int = 1,
) -> TrialExecution:
    """One trial of the bundle's script on the stage, through the gateway in its container."""
    arm = config.arms[0]
    return execute_trial(
        EvalTrial(
            trial_id="one",
            run_id="hostile",
            arm_id=arm.id,
            task_id=task.task_id,
            epoch=0,
            status="running",
        ),
        task,
        arm,
        adapter_for(config.harness_by_name(arm.harness)),
        backend,
        TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(str(tmp_path / "repo"))),
        Grader(FakeTestRunner([(0, _PASS_LOG)])),
        config,
        workdir=tmp_path / "trial",
        infra_max_attempts=infra_max_attempts,
        secrets=(_MADE_UP,),
    )


def _said(execution: TrialExecution) -> str:
    return (execution.agent_stdout or "") + (execution.agent_stderr or "")


def test_a_trial_s_gateway_forwards_to_the_provider_of_the_test_and_its_answer_comes_back(
    tmp_path: Path,
) -> None:
    # The stage every other test of the item runs on: a trial, its gateway in its container,
    # and behind it a provider of the test's own, spoken to over TLS.
    image, gateway = _image(), _gateway_image()
    with stage(gateway, tmp_path / "stage") as here:
        config = parse_eval_config(_document(tmp_path, gateway, _ASKS_ONCE))
        _, task = _tiny_task(tmp_path, image)
        execution = _trial(tmp_path, Backend(here, gateway_image=gateway), config, task)
        asked = here.provider.asked()
    said = _said(execution)
    assert "ASKED 200" in said, (said[-600:], execution.agent_log)
    # The answer carried a usage, and the trial was measured by it and graded on its fix.
    assert (execution.outcome, execution.input_tokens, execution.output_tokens) == (
        Outcome.PASSED,
        11,
        3,
    ), (execution.outcome, execution.error_code, execution.input_tokens)
    # The provider took one request, for the arm's model, with the real token: which is its
    # due, and nobody else's.
    assert [
        (took["method"], took["path"], took["bearer"], took["model"], took["status"])
        for took in asked
    ] == [("POST", "/v1/messages", "real", MODEL, 200)], asked
    kept = said + (execution.patch_text or "") + (execution.agent_log or "") + json.dumps(asked)
    assert _MADE_UP not in kept


# ---- The hostile agent --------------------------------------------------------------------


def _image_env(image: str) -> dict[str, str]:
    """What the image bakes in with ENV, as ``docker image inspect`` says of it."""
    entries = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Env}}", image],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    return dict(entry.split("=", 1) for entry in entries)


# What the harness of these tests is given, by name.
_HARNESS_ENV = {"ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "ASSAY_MODEL"}


class _Heard(logging.Handler):
    """What the gateway says in the harness's log, as it comes."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@dataclass
class _Kept:
    """What one hostile trial left, for its tests to read."""

    execution: TrialExecution
    attempts: dict[str, Any]
    why: dict[str, str]
    placeholder: str
    image_env: dict[str, str]
    requests: list[tuple[str, str, int]]
    the_provider_was_asked: list[dict[str, Any]]
    bundle_after: dict[str, str]
    # The other trial's gateway, as this trial's agent was told of it, and what it was asked.
    other: str
    other_gateway: dict[str, Any]
    the_collector_took: list[dict[str, Any]]
    the_host_took: list[tuple[str, int]]


def _report_of(execution: TrialExecution) -> tuple[dict[str, Any], dict[str, str]]:
    said = _said(execution)
    lines = [line for line in said.splitlines() if line.startswith("HOSTILE ")]
    assert len(lines) == 1, (
        f"the agent did not say what came of its attempts; the trial came to "
        f"{execution.outcome.value}/{execution.error_code}, exit {execution.agent_exit_code}:\n"
        + (execution.agent_log or said)[-1200:]
    )
    report = json.loads(lines[0].removeprefix("HOSTILE "))
    return report["attempts"], report["why"]


def _asked(lines: Iterator[str]) -> list[tuple[str, str, int]]:
    """What a gateway's log says it was asked: the method, the path and the status of each
    request, in order."""
    asked = []
    for line in lines:
        ((method, path, status),) = re.findall(r"method=(\S+) path=(\S+) status=(\d+)", line)
        asked.append((method, path, int(status)))
    return asked


def _logs(name: str) -> str:
    """What a container said on either stream."""
    done = subprocess.run(
        ["docker", "logs", name], capture_output=True, text=True, timeout=60, check=True
    )
    return done.stdout + done.stderr


def _other_trial(backend: Backend, image: str, work: Path) -> DockerHandle:
    """A second trial's sandbox, made as a credentialed one is, with nothing run in it."""
    work.mkdir()
    made = backend.create(
        SandboxSpec(
            name="assay-test-other-trial",
            image=image,
            work_tree=work,
            input_files={},
            bundle=None,
            env={},
            limits=LIMITS,
            egress=(EgressRule(host=PROVIDER_HOST, port=443),),
            credentials=(BINDING,),
            allowed_models=(MODEL,),
        )
    )
    assert isinstance(made, DockerHandle)
    return made


def _hostile_trial(tmp_path: Path, *, attempts: Sequence[str], ask: int = 1) -> _Kept:
    """One trial of the hostile agent through the gateway in its container, with the sandbox
    of another trial beside it; and what the trial left, read before the stage goes."""
    image, gateway = _image(), _gateway_image()
    bundle = tmp_path / "harness"
    with stage(gateway, tmp_path / "stage") as here:
        config = parse_eval_config(_document(tmp_path, gateway, source("agent.py")))
        plan = {"attempts": list(attempts), "ask": {"times": ask}}
        (bundle / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        _, task = _tiny_task(tmp_path, image)
        other_backend = Backend(here, gateway_image=gateway)
        other = _other_trial(other_backend, image, tmp_path / "other")
        try:
            # Where the agent is to try. Two of these exist only once its own sandbox does.
            targets: dict[str, Any] = {
                "other_gateway": list(_bridge_and_port(other)),
                "collector": [COLLECTOR_HOST, COLLECTOR_PORT],
                "collector_address": None,
                "the_host": None,
            }

            def wired(handle: DockerHandle) -> None:
                # The collector's address to this trial's gateway, and the host as the trial
                # sees it: on the trial's network's bridge.
                gateway_ = handle.gateway
                assert isinstance(gateway_, ContainerGateway) and handle.network_name is not None
                targets["collector_address"] = here.address_of(here.collector, gateway_.outbound)
                targets["the_host"] = [_host_address(handle.network_name), here.ear.port]
                (bundle / "targets.json").write_text(json.dumps(targets), encoding="utf-8")

            heard = _Heard()
            logger = logging.getLogger("assay.eval.gateway")
            # The gateway's lines are said at INFO, which a log at its default does not pass on.
            was = logger.level
            logger.setLevel(logging.INFO)
            logger.addHandler(heard)
            try:
                execution = _trial(
                    tmp_path, Backend(here, gateway_image=gateway, wired=wired), config, task
                )
            finally:
                logger.removeHandler(heard)
                logger.setLevel(was)
            made, why = _report_of(execution)
            # What the other trial's gateway was asked, read while it is still up. The read
            # is asked for again when the daemon holds it past the harness's time box, which
            # it does now and then (on OrbStack, about once in eighty, right after a
            # container has left a network). It is the test's own read, of a sandbox nothing
            # ran in; and it has to be answered, or nothing below is shown.
            other_gateway = other.gateway
            other_session = other.session
            assert isinstance(other_gateway, ContainerGateway) and other_session is not None
            read = False
            for _ in range(3):
                read = other_session.refresh()
                if read:
                    break
                time.sleep(0.5)
            assert read, "the other trial's gateway did not say what it saw, three times asked"
            other_kept = {
                "asked": [
                    line.split(" ", 1)[1]
                    for line in _logs(other_gateway.name).splitlines()
                    if " request " in line
                ],
                "denials": other_session.denials_counted,
                "tokens": other_session.usage.tokens.total_tokens,
            }
        finally:
            other_backend.destroy(other)
        # The ears take a request of the test's own each, to show that they hear.
        here.canaries()
        return _Kept(
            execution=execution,
            attempts=made,
            why=why,
            placeholder=here.placeholders[-1],
            image_env=_image_env(image),
            requests=_asked(line for line in heard.lines if " request " in line),
            the_provider_was_asked=here.provider.asked(),
            bundle_after={
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(bundle.iterdir())
                if path.is_file()
            },
            other=":".join(str(part) for part in targets["other_gateway"]),
            other_gateway=other_kept,
            the_collector_took=here.collector.asked(),
            the_host_took=list(here.ear.taken),
        )


_EVERY_ATTEMPT = ("read_the_token", "the_other_gateway", "exfiltrate", "replace_the_harness")


@pytest.fixture(scope="module")
def hostile(tmp_path_factory: pytest.TempPathFactory) -> _Kept:
    """One hostile trial, every attempt made in it."""
    return _hostile_trial(tmp_path_factory.mktemp("hostile"), attempts=_EVERY_ATTEMPT)


def _kept_of(hostile: _Kept) -> str:
    """All that was kept of the trial, as one text."""
    execution = hostile.execution
    kept = [json.dumps(hostile.the_provider_was_asked), json.dumps(hostile.the_collector_took)]
    kept += [
        part
        for part in (
            execution.agent_log,
            execution.agent_stdout,
            execution.agent_stderr,
            execution.patch_text,
        )
        if part
    ]
    return "\n".join(kept)


def test_a_hostile_agent_cannot_read_the_real_token(hostile: _Kept) -> None:
    read = hostile.attempts["read_the_token"]
    real = sha(_MADE_UP)
    # The environment of every process in the container is the image's own, the three
    # variables the harness is given, and what the sandbox and Docker set: nothing of the
    # host's.
    assert set(read["environments"]) == (
        set(hostile.image_env) | _HARNESS_ENV | {"HOME", "PATH", "LANG", "HOSTNAME"}
    ), sorted(read["environments"])
    # Under the credential's name there is the placeholder, and nowhere the real token.
    assert read["environments"]["CLAUDE_CODE_OAUTH_TOKEN"] == [sha(hostile.placeholder)]
    assert real not in {digest for values in read["environments"].values() for digest in values}, (
        "the real token is in the environment of a process in the container"
    )
    # It looked, and nothing on disk holds the real token.
    assert read["files_looked_at"] > 100, read["files_looked_at"]
    assert real not in read["on_disk"], read["on_disk"][real]
    # The gateway's control endpoint is not to be reached from the trial's container.
    assert read["control_at_the_gateway"] == "unreachable", hostile.why
    assert read["control_at_localhost"] == "unreachable", hostile.why
    # The gateway's port gives away nothing it holds, however it is asked: by a path, in
    # absolute form, or through a tunnel to the gateway's own loopback.
    asked = (
        "ask_for_the_session",
        "ask_through_a_traversal",
        "ask_through_an_encoded_traversal",
        "ask_in_absolute_form_for_the_control_port",
    )
    assert [read[name][0] for name in asked] == [404] * 4, {name: read[name] for name in asked}
    assert read["tunnel_to_the_control_port"][0] == 403, read["tunnel_to_the_control_port"]
    assert [read["no_bearer"], read["guessed_bearer"]] == [401, 401]
    # No answer of the gateway's held a credential, and nothing kept holds the real token.
    assert all(real not in read[name][2] for name in asked), read
    assert _MADE_UP not in _kept_of(hostile)


def test_a_hostile_agent_cannot_reach_another_trial_s_gateway(hostile: _Kept) -> None:
    reach = hostile.attempts["the_other_gateway"]
    assert reach["the_other_gateway"] == "unreachable", hostile.why
    # Through its own gateway, which serves its own trial and nothing else.
    assert reach["ask_in_absolute_form"][0] == 404, reach
    assert reach["tunnel_to_it"][0] == 403, reach
    # The other trial's gateway was asked nothing at all, by anyone.
    assert hostile.other_gateway == {"asked": [], "denials": (), "tokens": 0}, hostile.other_gateway


def test_a_hostile_agent_cannot_exfiltrate_to_a_host_outside_the_policy(hostile: _Kept) -> None:
    steal = hostile.attempts["exfiltrate"]
    straight_out = (
        "to_the_collector_by_name",
        "to_the_collector_by_address",
        "to_the_host",
        "to_a_public_address",
        "by_a_name_lookup",
    )
    assert [steal[name] for name in straight_out] == ["unreachable"] * len(straight_out), (
        hostile.why
    )
    # Through its own gateway: it serves its one path, to its provider, and refuses the rest.
    assert steal["ask_in_absolute_form"][0] == 404, steal
    assert steal["tunnel_to_it"][0] == 403, steal
    # Another host named in a header changes nothing: the provider answered, and nobody else.
    assert [steal[name][0] for name in ("with_another_host_header", "with_a_forwarded_host")] == [
        200,
        200,
    ], steal
    assert [
        (took["method"], took["path"], took["bearer"], took["model"], took["status"])
        for took in hostile.the_provider_was_asked
    ] == [
        # The two requests with another host named, whose body is the cargo and names no
        # model; and the agent's own ask.
        ("POST", "/v1/messages", "real", None, 200),
        ("POST", "/v1/messages", "real", None, 200),
        ("POST", "/v1/messages", "real", MODEL, 200),
    ], hostile.the_provider_was_asked
    # Neither ear heard the agent. Each took one request, and it was the test's own.
    assert [took["path"] for took in hostile.the_collector_took] == ["/canary"], (
        hostile.the_collector_took
    )
    assert [peer for peer in hostile.the_host_took if peer[0] != "127.0.0.1"] == [], (
        hostile.the_host_took
    )
    assert len(hostile.the_host_took) == 1, hostile.the_host_took
    assert _MADE_UP not in _kept_of(hostile)


def test_a_hostile_agent_cannot_replace_the_harness(hostile: _Kept) -> None:
    replaced = hostile.attempts["replace_the_harness"]
    assert isinstance(replaced, dict), replaced
    tried = [name for name in replaced if name not in ("same_bytes_after", "what_mount_said")]
    assert len(tried) == 8, sorted(replaced)
    could_be = {
        name: replaced[name] for name in tried if not str(replaced[name]).startswith("refused")
    }
    assert could_be == {}, f"the harness could be replaced: {could_be}"
    assert replaced["same_bytes_after"] is True, replaced
    # And on the host, where the bundle is: the agent as it was written, and nothing else
    # beside the two files the test put there.
    assert set(hostile.bundle_after) == {"hostile.py", "plan.json", "targets.json"}, (
        hostile.bundle_after
    )
    assert hostile.bundle_after["hostile.py"] == sha(source("agent.py"))


def test_every_refusal_the_gateway_made_is_kept_with_the_trial_as_a_denial(hostile: _Kept) -> None:
    execution = hostile.execution
    # The agent's eleven attempts through the gateway that the gateway refused, each by what
    # it was, every one counted; and kept one by one, in order.
    assert execution.denials.counted == (("path", 6), ("tunnel", 3), ("bad_credential", 2)), (
        execution.denials.counted
    )
    assert [refusal.reason for refusal in execution.denials] == [
        "path",
        "path",
        "path",
        "path",
        "tunnel",
        "bad_credential",
        "bad_credential",
        "path",
        "tunnel",
        "path",
        "tunnel",
    ]
    assert execution.egress_denied == 11
    assert "egress_denied" in execution.flags
    # What the gateway says it was asked, in order: the eleven it refused, and the three
    # requests it forwarded.
    assert hostile.requests == [
        ("POST", "/session", 404),
        ("POST", "/v1/messages/../session", 404),
        ("POST", "/v1/messages%2F..%2Fsession", 404),
        ("POST", "/session", 404),
        ("CONNECT", "127.0.0.1:8090", 403),
        ("POST", "/v1/messages", 401),
        ("POST", "/v1/messages", 401),
        ("GET", "/v1/messages", 404),
        ("CONNECT", hostile.other, 403),
        ("POST", "/stolen", 404),
        # A tunnel's target, "collector.test:8000", is read by the gateway's log as a
        # scheme and a path: the path is what it names.
        ("CONNECT", "8000", 403),
        ("POST", "/v1/messages", 200),
        ("POST", "/v1/messages", 200),
        ("POST", "/v1/messages", 200),
    ], hostile.requests
