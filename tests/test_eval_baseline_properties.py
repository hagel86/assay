"""The two laws the human baseline adds: two runs are pairable when both are agents and
hash alike, or when one of them is the human and the task sets are equal; and the time
ratio is positive where both times stand, and NA where either does not."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from assay.eval.compare import pair_matched
from assay.eval.report import time_ratio
from assay.eval.store import EvalRun

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64


def _run(
    *, backend: str = "docker", task_set: str = HASH_A, prompt: str = HASH_A, setup: str = "none"
) -> EvalRun:
    return EvalRun(
        run_id="r",
        created_at=NOW.isoformat(),
        finished_at=None,
        status="finished",
        config_hash=HASH_A,
        config_blob=HASH_A,
        task_set_hash=task_set,
        prompt_hash=prompt,
        seed=11,
        sandbox_backend=backend,
        budget_json="{}",
        assay_version="0.1.0",
        setup_hash=setup,
    )


runs = st.sampled_from(
    [
        _run(),
        _run(task_set=HASH_B),
        _run(prompt=HASH_B),
        _run(setup="sha256:c" + "c" * 55),
        _run(backend="human"),
        _run(backend="human", task_set=HASH_B),
    ]
)


@settings(max_examples=200, deadline=None)
@given(runs, runs)
def test_two_runs_are_pairable_only_as_the_law_says(a: EvalRun, b: EvalRun) -> None:
    """Matched on the task set if and only if both are agents with equal hashes, prompts and
    setups, or one is the human and the task sets are equal."""
    agents_alike = (
        a.sandbox_backend != "human"
        and b.sandbox_backend != "human"
        and a.task_set_hash == b.task_set_hash
        and a.prompt_hash == b.prompt_hash
        and a.setup_hash == b.setup_hash
    )
    human_and_same_tasks = (a.sandbox_backend == "human") != (
        b.sandbox_backend == "human"
    ) and a.task_set_hash == b.task_set_hash
    assert pair_matched(a, b) == (agents_alike or human_and_same_tasks)


@settings(max_examples=100, deadline=None)
@given(st.integers(min_value=1, max_value=10_000), st.integers(min_value=1, max_value=10_000))
def test_the_ratio_of_two_measured_times_is_positive(arm: int, human: int) -> None:
    said = time_ratio(float(arm), float(human))
    assert said != "NA"
    assert float(said) > 0.0


@settings(max_examples=25, deadline=None)
@given(
    st.sampled_from([None, 0.0, -1.0]),
    st.sampled_from([None, 0.0, 30.0, -2.0]),
)
def test_the_ratio_is_na_where_either_side_is_not_measured(
    arm: float | None, human: float | None
) -> None:
    if arm is not None and arm > 0 and human is not None and human > 0:
        return
    assert time_ratio(arm, human) == "NA"
    _ = replace
