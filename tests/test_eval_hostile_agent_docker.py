"""Opt-in Docker integration tests: a hostile agent on a trial that has a credential.

Item 6 of the testing-methods brief. They run with the other tests marked ``integration``,
in CI's Docker job, and need what those need, and ``openssl``.

The agent is a script of the test's own, run as the harness bundle of a real trial: a real
sandbox, a real gateway in its container, on a real daemon. What stands where the world
would be is ``tests/hostile_agent/``: a provider of the test's own, behind the gateway.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hostile_agent.stage import BASE_URL, MODEL, PROVIDER_HOST, Backend, Stage, stage
from test_eval_docker_egress_docker import _MADE_UP, _gateway_image, _image, _tiny_task

from assay.eval.adapters.registry import adapter_for
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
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
    (bundle / "harness.py").write_text(script, encoding="utf-8")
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
                "command": ["python3", "/opt/harness/harness.py"],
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
    tmp_path: Path, here: Stage, config: EvalConfig, task: EvalTask, *, script: str
) -> TrialExecution:
    """One trial of ``script`` on the stage, through the gateway in its container."""
    (tmp_path / "harness" / "harness.py").write_text(script, encoding="utf-8")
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
        Backend(here, gateway_image=_gateway_image()),
        TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(str(tmp_path / "repo"))),
        Grader(FakeTestRunner([(0, _PASS_LOG)])),
        config,
        workdir=tmp_path / "trial",
        infra_max_attempts=1,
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
        execution = _trial(tmp_path, here, config, task, script=_ASKS_ONCE)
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
