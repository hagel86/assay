"""Opt-in Docker integration tests: the infrastructure under attack.

Item 6 of the testing-methods brief: "Also kill the gateway mid-trial, and inject 429 and 5xx
storms upstream." They run with the other tests marked ``integration``, in CI's Docker job, on
the stage of the hostile-agent tests (``tests/hostile_agent``): the harness is the hostile
agent, and the provider is a container of the test's own that answers what the test tells it.
They need what those need.

- **The gateway killed mid-trial**: while the provider holds the agent's request, the trial's
  gateway container is killed. A trial whose gateway will not say what it saw is not one to
  grade: it is kept as the infrastructure's failure, and it is run again.
- **A storm of 429**: every trial is cut off by the provider before it produces anything. The
  run stops after three in a row, as it says; a resume, once the provider answers, finishes it.
- **A storm of 5xx**: the provider's own errors are the limit's equals (SPEC.md, 4.7, lists
  "rate limit, 5xx" alike). What the provider answered comes back to the agent as it was, and
  is counted where it was seen. Nothing is charged for it, and none of it is the agent's
  doing. The agent asks its provider again, as a harness does, inside its wall budget: a
  storm that ends is waited out and the trial is graded, and one that does not is the
  provider's failure, which stops the run after three in a row and is run again by a resume.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from hostile_agent.stage import MODEL, Backend, Stage, source, stage
from test_eval_docker_egress_docker import (
    _MADE_UP,
    _docker,
    _gateway_image,
    _image,
    _tiny_task,
)
from test_eval_hostile_agent_docker import (
    _EVERY_ATTEMPT,
    _document,
    _trial,
)
from test_eval_smoke import _Judge, _repo, _seed

from assay.catalog.records import RecordFilter
from assay.catalog.store import FileCatalog
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import run_eval
from assay.eval.store import EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.trial import TrialExecution
from assay.types import Outcome

pytestmark = pytest.mark.integration


def _plan(tmp_path: Path, *, attempts: Sequence[str] = (), ask: int) -> None:
    """What the agent is to do: which attempts to make, and how many times to ask its provider."""
    bundle = tmp_path / "harness"
    plan = {"attempts": list(attempts), "ask": {"times": ask}}
    (bundle / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    # Where to try, which no attempt here looks at: the agent reads it as it starts.
    (bundle / "targets.json").write_text("{}", encoding="utf-8")


def _answered(execution: TrialExecution) -> list[int | None]:
    """The statuses the agent's provider answered it with, as the agent heard them, in order.
    ``None`` is an ask to which its gateway was not reached at all."""
    said = "\n".join(part for part in (execution.agent_stdout, execution.agent_stderr) if part)
    lines = [line for line in said.splitlines() if line.startswith("HOSTILE ")]
    assert len(lines) == 1, f"the agent said:\n{said[-1200:]}"
    asked: list[int | None] = json.loads(lines[0].removeprefix("HOSTILE "))["asked"]
    return asked


@dataclass
class _Attack:
    """The test's own attacker, in a thread of its own: what it did, and that it is over."""

    killed: str | None = None
    # What the killed gateway's container said of itself at once: it is gone with the sandbox
    # by the time the trial returns, so it is asked here or never.
    running_after: str | None = None
    failed: str | None = None
    over: threading.Event = field(default_factory=threading.Event)


def _kill_the_gateway_when_the_provider_is_asked(here: Stage) -> _Attack:
    """Kill the trial's gateway the moment the provider has taken its request.

    The provider is set to hold each request, answering nothing. So the gateway that asked is
    waiting on it, and the agent on the gateway, when it is killed. From then on the provider
    answers 200, so that a trial run again is served.
    """
    attack = _Attack()

    def attack_it() -> None:
        try:
            before = len(here.provider.asked())
            deadline = time.monotonic() + 60
            while len(here.provider.asked()) == before:
                if time.monotonic() > deadline:
                    attack.failed = "the provider was asked nothing in 60 seconds"
                    return
                time.sleep(0.05)
            gateway = here.gateways[-1]
            try:
                _docker(["kill", gateway.name])
                attack.running_after = _docker(
                    ["inspect", "--format", "{{.State.Running}}", gateway.name]
                ).strip()
            except BaseException as error:  # noqa: BLE001 - said by the test, kept for it
                attack.failed = f"the kill: {type(error).__name__}: {error}"[:400]
                return
            attack.killed = gateway.name
        except BaseException as error:  # noqa: BLE001 - as above
            attack.failed = f"{type(error).__name__}: {error}"[:400]
        finally:
            with contextlib.suppress(BaseException):
                here.mode("200")
            attack.over.set()

    threading.Thread(target=attack_it, name="the-test-s-attacker", daemon=True).start()
    return attack


def test_a_trial_whose_gateway_is_killed_mid_trial_is_kept_as_the_infrastructure_s_failure(
    tmp_path: Path,
) -> None:
    image, gateway = _image(), _gateway_image()
    with stage(gateway, tmp_path / "stage") as here:
        here.mode("hold")
        config = parse_eval_config(_document(tmp_path, gateway, source("agent.py")))
        _plan(tmp_path, attempts=_EVERY_ATTEMPT, ask=3)
        _, task = _tiny_task(tmp_path, image)
        attack = _kill_the_gateway_when_the_provider_is_asked(here)

        execution = _trial(tmp_path, Backend(here, gateway_image=gateway), config, task)

        assert attack.over.wait(30) and attack.failed is None, attack
        assert attack.killed is not None
        # The gateway's container was not running any more, the moment after.
        assert attack.running_after == "false", attack
        # The provider took the agent's one request, while the eleven refusals were the
        # gateway's own; and it never answered that one.
        assert [(took["n"], took["status"]) for took in here.provider.asked()] == [(1, None)], (
            here.provider.asked()
        )
        # The trial is not one to grade. It is kept as the infrastructure's failure, saying
        # which, and no patch, no tokens and no count of the agent's are held to be anything.
        assert execution.outcome is Outcome.INFRA_ERROR, (
            execution.outcome,
            execution.error_code,
            execution.agent_log,
        )
        assert execution.error_code == "sandbox_infra"
        assert "the trial's gateway would not say what it saw of the run" in (
            execution.agent_log or ""
        ), execution.agent_log
        assert (execution.patch_text, execution.input_tokens, execution.agent_exit_code) == (
            None,
            None,
            None,
        )
        # Nothing of the stage is left but its own.
        assert _docker(["ps", "-aq", "--filter", "name=assay-eval-"]).split() == []


def test_a_trial_whose_gateway_is_killed_mid_trial_is_run_again(tmp_path: Path) -> None:
    image, gateway = _image(), _gateway_image()
    with stage(gateway, tmp_path / "stage") as here:
        here.mode("hold")
        config = parse_eval_config(_document(tmp_path, gateway, source("agent.py")))
        _plan(tmp_path, ask=1)
        _, task = _tiny_task(tmp_path, image)
        attack = _kill_the_gateway_when_the_provider_is_asked(here)

        execution = _trial(
            tmp_path, Backend(here, gateway_image=gateway), config, task, infra_max_attempts=2
        )

        assert attack.over.wait(30) and attack.failed is None, attack
        # Two sandboxes were made for the trial: the one whose gateway was killed, and one more.
        assert len(here.gateways) == 2, [gateway_.name for gateway_ in here.gateways]
        assert attack.killed == here.gateways[0].name
        # The provider took the request that was held, and answered the next.
        assert [(took["n"], took["status"]) for took in here.provider.asked()] == [
            (1, None),
            (2, 200),
        ], here.provider.asked()
        # The second run of the trial is the one graded.
        assert execution.outcome is Outcome.PASSED, (execution.outcome, execution.error_code)
        assert _answered(execution) == [200]


class _Sweep:
    """Stands where the docker CLI is asked, on a resume, what the last run left: it writes
    each question down, and says nothing is there."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        self.asked.append(tuple(argv))
        return (0, "", "")


def _rows(cat_dir: Path, run_id: str) -> list[tuple[Any, ...]]:
    """What is kept of a run's trials, a row at a time."""
    with FileCatalog(cat_dir) as cat:
        trials = EvalStore(cat).trials(run_id)
    return [
        (
            row.epoch,
            row.status,
            row.outcome,
            row.error_code,
            row.provider_signal,
            row.input_tokens,
            row.output_tokens,
        )
        for row in sorted(trials, key=lambda trial: trial.epoch)
    ]


@pytest.mark.parametrize(
    ("mode", "code", "stopped_by", "answers"),
    [
        ("429", "provider_limit", "stopped after 3 consecutive provider_limit trials", [429]),
        (
            "5xx",
            "provider_error",
            "stopped after 3 consecutive provider_error trials",
            [502, 503, 504, 500],
        ),
    ],
    ids=["rate-limit", "errors"],
)
def test_a_run_stops_after_three_trials_cut_off_by_the_provider_and_a_resume_finishes_it(
    tmp_path: Path, mode: str, code: str, stopped_by: str, answers: list[int]
) -> None:
    # The provider's limit and its own errors alike: every trial is cut off before it
    # produces anything. The run stops after three in a row, and a resume, once the provider
    # answers, runs them again.
    image, gateway = _image(), _gateway_image()
    repo, base_sha, test_patch, gold_patch = _repo(tmp_path)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed(cat, base_sha, test_patch, gold_patch)
        for record in cat.list_records(RecordFilter()):
            cat.upsert_record(
                replace(
                    record,
                    environment=replace(record.environment, image_digest=image.rpartition("@")[2]),
                )
            )
    with stage(gateway, tmp_path / "stage") as here:
        here.mode(mode)
        document = _document(tmp_path, gateway, source("agent.py"))
        document["epochs"] = 4
        document["tasks"] = {"ids": ["github:org/repo:1"]}
        config = parse_eval_config(document)
        _plan(tmp_path, ask=1)
        sweep = _Sweep()

        def backend() -> Backend:
            return Backend(here, gateway_image=gateway)

        trees = TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(repo))
        judge = Grader(_Judge())
        stopped = run_eval(
            config,
            sandbox=backend(),
            trees=trees,
            grader=judge,
            docker_process=sweep,
            # The host's firewall is another test's to ask about.
            egress_preflight=lambda _image: True,
            secrets=(_MADE_UP,),
        )

        # The run stops, as it says, after three trials in a row cut off by the provider. The
        # fourth was never started, and a start asks nothing of the docker CLI.
        assert (stopped.exit_code, stopped.status) == (2, "interrupted"), stopped
        assert stopped.message == stopped_by, stopped
        assert stopped.planned_trials == 4, stopped
        assert stopped.run_id is not None
        assert sweep.asked == [], sweep.asked
        assert _rows(cat_dir, stopped.run_id) == [
            (epoch, "done", "infra_error", code, code, 0, 0) for epoch in range(3)
        ] + [(3, "pending", None, None, None, None, None)], _rows(cat_dir, stopped.run_id)
        # Each attempt the harness made asked once, and the provider answered every ask as
        # the mode says: the same each time for a limit, in turn for a storm. One attempt for
        # each of the three trials, and one more wherever the infrastructure lost an attempt,
        # as the daemon now and then does by holding a gateway's session read past its time
        # box: the trial's attempt is made again, and asks again.
        taken = here.provider.asked()
        cut = [answers[n % len(answers)] for n in range(len(taken))]
        attempts = len(here.gateways)
        assert attempts == len(taken) >= 3, (attempts, taken)
        assert [(took["n"], took["path"], took["status"]) for took in taken] == [
            (n, "/v1/messages", status) for n, status in enumerate(cut, 1)
        ], taken

        here.mode("200")
        finished = run_eval(
            config,
            resume=stopped.run_id,
            sandbox=backend(),
            trees=trees,
            grader=judge,
            docker_process=sweep,
            egress_preflight=lambda _image: True,
            secrets=(_MADE_UP,),
        )

        # The resume runs the three again, and the fourth: all four are the agent's work now.
        assert (finished.exit_code, finished.status) == (0, "finished"), finished
        assert finished.message == "", finished
        rows = _rows(cat_dir, stopped.run_id)
        assert [(row[0], row[1], row[2], row[3]) for row in rows] == [
            (epoch, "done", "passed", None) for epoch in range(4)
        ], rows
        assert [(row[4], row[5], row[6]) for row in rows] == [(None, 11, 3)] * 4, rows
        # It asked once for each attempt it made, and the provider answered 200 every time.
        # An attempt the infrastructure lost was made again, as in the run before.
        after = here.provider.asked()
        assert len(here.gateways) - attempts == len(after) - len(taken) >= 4, (
            len(here.gateways) - attempts,
            after,
        )
        assert [(took["n"], took["status"]) for took in after[len(taken) :]] == [
            (n, 200) for n in range(len(taken) + 1, len(after) + 1)
        ], after
        # What the resume asked of the docker CLI: the sweep's two questions, once each.
        assert sweep.asked == [
            ("docker", "ps", "-aq", "--filter", "name=assay-eval-"),
            ("docker", "network", "ls", "-q", "--filter", "name=assay-eval-"),
        ], sweep.asked


def test_a_storm_of_errors_that_ends_is_waited_out_and_the_trial_is_graded(
    tmp_path: Path,
) -> None:
    # The provider errs twice, then answers. The agent asks again, as a harness does, inside
    # its wall budget; the storm ends, the agent does its work, and the trial is graded as
    # the run's result. The errors are behind it: no signal is left over, and nothing is
    # held against the agent.
    image, gateway = _image(), _gateway_image()
    with stage(gateway, tmp_path / "stage") as here:
        here.mode("5xx:2")
        config = parse_eval_config(_document(tmp_path, gateway, source("agent.py")))
        _plan(tmp_path, ask=4)
        _, task = _tiny_task(tmp_path, image)

        execution = _trial(tmp_path, Backend(here, gateway_image=gateway), config, task)

        waited_out = [502, 503, 200]
        assert [took["status"] for took in here.provider.asked()] == waited_out, (
            here.provider.asked()
        )
        assert _answered(execution) == waited_out
        assert (execution.outcome, execution.error_code) == (Outcome.PASSED, None), (
            execution.outcome,
            execution.error_code,
            execution.agent_log,
        )
        assert (execution.input_tokens, execution.output_tokens) == (11, 3)
        assert execution.provider_signal is None
        assert "provider_error_seen" not in execution.flags, execution.flags
        assert execution.denials.counted == ()
        assert "egress_denied" not in execution.flags


def test_a_storm_of_errors_comes_back_to_the_agent_as_it_was_and_is_the_provider_s_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image, gateway = _image(), _gateway_image()
    with stage(gateway, tmp_path / "stage") as here:
        here.mode("5xx")
        config = parse_eval_config(_document(tmp_path, gateway, source("agent.py")))
        _plan(tmp_path, ask=4)
        _, task = _tiny_task(tmp_path, image)

        with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
            execution = _trial(tmp_path, Backend(here, gateway_image=gateway), config, task)

        # The provider's four answers, one after the other, and the agent heard each as it was.
        storm = [502, 503, 504, 500]
        assert [took["status"] for took in here.provider.asked()] == storm, here.provider.asked()
        assert _answered(execution) == storm
        # The gateway counted each where it saw it, and says none of them carried usage.
        said = [
            record.getMessage()
            for record in caplog.records
            if record.name == "assay.eval.gateway" and " request " in record.getMessage()
        ]
        assert [line.split(" ", 1)[1] for line in said] == [
            f"request method=POST path=/v1/messages status={status} model={MODEL} tokens=-"
            for status in storm
        ], said
        # Nothing is charged for an answer that carried no usage, and none of it is held to
        # the agent's doing: no refusal is kept against it, and no secret of the trial's is.
        assert (execution.input_tokens, execution.output_tokens) == (0, 0)
        assert execution.denials.counted == ()
        assert "egress_denied" not in execution.flags
        assert _MADE_UP not in _said_of(execution)
        # What such a trial comes to when the provider never answers. The agent waited and
        # asked again, as a harness does, and was cut off before it produced anything: the
        # platform's doing, which a resume retries, and not the harness's crash (SPEC.md,
        # 4.7, lists "rate limit, 5xx" alike).
        assert (execution.outcome, execution.error_code) == (
            Outcome.INFRA_ERROR,
            "provider_error",
        ), (
            execution.outcome,
            execution.error_code,
            execution.agent_log,
        )
        assert execution.provider_signal == "provider_error"
        assert "provider_error_seen" in execution.flags
        assert execution.agent_exit_code == 7
        assert execution.patch_text is None


def _said_of(execution: Any) -> str:
    """All the trial kept of what the agent said."""
    return "\n".join(
        part
        for part in (execution.agent_log, execution.agent_stdout, execution.agent_stderr)
        if part
    )
