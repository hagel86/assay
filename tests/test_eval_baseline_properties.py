"""The laws the human baseline adds: two runs are pairable when both are agents and
hash alike, or when one of them is the human and the task sets are equal; the time
ratio is positive where both times stand, and NA where either does not; and the reader
of a person's results file ends in entries or a BaselineError, whatever the file holds."""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay.eval.baseline import BaselineError, read_results
from assay.eval.compare import pair_matched
from assay.eval.report import time_ratio
from assay.eval.setup import UNRECORDED_SETUP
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
        _run(setup=UNRECORDED_SETUP),
        _run(backend="human"),
        _run(backend="human", task_set=HASH_B),
    ]
)


@settings(max_examples=200, deadline=None)
@given(runs, runs)
def test_two_runs_are_pairable_only_as_the_law_says(a: EvalRun, b: EvalRun) -> None:
    """Matched on the task set if and only if both are agents with equal hashes, prompts and
    setups as a comparison reads the setups, or one is the human and the task sets are
    equal."""
    from assay.eval.setup import same_setup

    agents_alike = (
        a.sandbox_backend != "human"
        and b.sandbox_backend != "human"
        and a.task_set_hash == b.task_set_hash
        and a.prompt_hash == b.prompt_hash
        and same_setup(a.setup_hash, b.setup_hash)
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


def test_the_ratio_is_na_where_a_time_is_zero() -> None:
    assert time_ratio(30.0, 0.0) == "NA"
    assert time_ratio(0.0, 30.0) == "NA"


# --- the reader ----------------------------------------------------------------------------------

READER_DOCS = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(max_size=8),
    ),
    lambda one: st.one_of(
        st.lists(one, max_size=4),
        st.dictionaries(st.text(max_size=4), one, max_size=4),
    ),
    max_leaves=12,
)
READER_PAYLOADS = st.one_of(
    st.binary(max_size=64),
    READER_DOCS.map(lambda doc: json.dumps(doc).encode("utf-8")),
)


@settings(max_examples=200, deadline=None)
@given(READER_PAYLOADS)
@example(
    payload=(
        b'{"results": [{"task_id": "t", "passed": true, "active_seconds": ' + b"9" * 400 + b"}]}"
    )
)
@example(payload=b'{"results": [\xff]}')
@example(payload=b"[" * 100_000 + b"]" * 100_000)
def test_the_results_reader_raises_nothing_but_a_baseline_error(payload: bytes) -> None:
    """Whatever bytes a results file holds, reading it ends in entries or a BaselineError:
    no crash of the interpreter's own and no half-typed error."""
    with tempfile.TemporaryDirectory() as held:
        path = Path(held) / "results.json"
        path.write_bytes(payload)
        try:
            read_results(path)
        except BaselineError:
            pass


@settings(max_examples=100, deadline=None)
@given(READER_PAYLOADS)
def test_the_baseline_record_reader_raises_nothing_but_a_baseline_error(payload: bytes) -> None:
    """Whatever a host writes into ``baseline_json``, reading it ends in a record or a
    BaselineError naming the run — never a KeyError, a TypeError or a traceback."""
    from assay.eval.baseline import read_record

    payload_text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else payload
    try:
        held = json.loads(payload_text)
    except ValueError:
        held = payload_text
    try:
        read_record("run-1", held if isinstance(held, str) else json.dumps(held))
    except BaselineError:
        return
    assert isinstance(held, dict)
    assert isinstance(held.get("label"), str)


def test_a_count_of_true_is_no_count() -> None:
    """A bool is an int to Python and no count to the reader: a record whose tasks or
    whose passed is true is refused naming the run, as a record that holds no count is,
    for anything else a host can write in the column is refused."""
    import pytest

    from assay.eval.baseline import read_record

    for count in ("tasks", "passed"):
        held = {"label": "a person", "tasks": 2, "passed": 1}
        held[count] = True
        with pytest.raises(BaselineError, match="run-1"):
            read_record("run-1", json.dumps(held))
