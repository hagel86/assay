"""The laws the drift alerts add: Fisher's exact test of a two-by-two table is a
probability that reads the table either way round and is the mass of the tables no more
likely than this one over the mass of them all; a paired table whose rows agree is no
alert at any seed; and alerts of one report arrive at the rate the level allows."""

from __future__ import annotations

import math
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assay.eval.drift import fisher_exact

CELLS = st.integers(min_value=0, max_value=12)
TABLES = st.tuples(CELLS, CELLS, CELLS, CELLS)


def _mass_of_no_more_likely(a: int, b: int, c: int, d: int) -> float:
    """The mass, over every table of the same margins, of the tables no more likely than
    the one given: Fisher's two-sided p, as the definition has it, computed the slow way."""
    n = a + b + c + d
    if n == 0:
        return 1.0
    r1, c1 = a + b, a + c
    low, high = max(0, c1 - (n - r1)), min(r1, c1)

    def weight(x: int) -> int:
        return math.comb(r1, x) * math.comb(n - r1, c1 - x)

    best = weight(a)
    every = sum(weight(x) for x in range(low, high + 1))
    unlikely = sum(weight(x) for x in range(low, high + 1) if weight(x) <= best)
    return unlikely / every


@settings(max_examples=300, deadline=None)
@given(TABLES)
def test_fisher_exact_is_a_probability_that_reads_the_table_either_way(
    table: tuple[int, int, int, int],
) -> None:
    """The p lies in (0, 1], and swapping the rows or the columns says the same."""
    a, b, c, d = table
    p = fisher_exact(a, b, c, d)
    assert 0.0 < p <= 1.0
    # the margins are the same either way round; the logs agree to a hair's breadth
    assert p == pytest.approx(fisher_exact(c, d, a, b), abs=1e-12)
    assert p == pytest.approx(fisher_exact(b, a, d, c), abs=1e-12)


@settings(max_examples=200, deadline=None)
@given(TABLES)
def test_fisher_exact_is_the_mass_of_the_no_more_likely_tables(
    table: tuple[int, int, int, int],
) -> None:
    a, b, c, d = table
    assert fisher_exact(a, b, c, d) == pytest.approx(_mass_of_no_more_likely(a, b, c, d), abs=1e-12)


@settings(max_examples=100, deadline=None)
@given(CELLS, CELLS)
def test_a_paired_table_of_agreeing_rows_is_one(b: int, c: int) -> None:
    """The paired exact test of a table whose two rows agree is 1: no drift at all."""
    from assay.eval.paired import mcnemar_exact

    assert mcnemar_exact(b, b) == 1.0
    assert mcnemar_exact(c, c) == 1.0


@settings(max_examples=100, deadline=None)
@given(st.integers(min_value=1, max_value=64))
def test_differences_all_zero_are_one_whatever_the_draws(k: int) -> None:
    """The equal-proportions law as the drift reader runs it: differences all zero —
    the run passed just what its baseline passed — give the exact test 1 whatever the
    draw count asks of it."""
    from assay.eval.paired import sign_flip_test

    assert sign_flip_test([0.0] * k, draws=1) == 1.0
    assert sign_flip_test([0.0] * k, draws=17) == 1.0


def test_two_hundred_seeds_of_one_coin_alert_at_no_more_than_the_level(
    tmp_path: Path,
) -> None:
    """The level is 0.05, and Holm across a report's family holds the false-alert rate
    at no more than it: 200 seeds of two runs drawn from one pass probability of one
    half — no drift there is — may alert no more than a twentieth of the pairs, and the
    exact test's p is far coarser than that at ten tasks of one coin."""
    import random

    from test_catalog_store import FakeClock
    from test_eval_drift import HASH, NOW, TASKS, _seed_catalog

    from assay.catalog.store import FileCatalog
    from assay.eval.config import load_eval_config
    from assay.eval.drift import drift_alerts
    from assay.eval.store import EvalArm, EvalStore
    from assay.types import Outcome

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        for seed in range(200):
            rng = random.Random(seed)
            for run_id in (f"a-{seed}", f"b-{seed}"):
                store.create_run(
                    run_id=run_id,
                    config_hash=HASH,
                    config_blob=cat.put_blob(b"{}"),
                    task_set_hash=HASH,
                    prompt_hash=HASH,
                    seed=seed,
                    sandbox_backend="docker",
                    budget_json="{}",
                    assay_version="0.1.0",
                )
                store.add_arm(
                    EvalArm(run_id, "arm-a", "fp-sweep", "fake", "1.0", None, None, "m1", "{}")
                )
                planned = store.plan_trials(run_id, [("arm-a", name, 0) for name in TASKS])
                for trial in planned:
                    store.finish_trial(
                        trial.trial_id,
                        Outcome.PASSED if rng.random() < 0.5 else Outcome.FAILED_TESTS,
                    )
                store.set_run_status(run_id, "finished")
                clock.advance(timedelta(seconds=1))
        from assay.eval.drift import _entities, _pairs

        held = drift_alerts(store, config, catalog=cat)
        pairs = len(_pairs(_entities(store)))
    assert pairs == 200 * 2 - 1
    # The level is 0.05 per family, and this is one family of every pair the sweep made.
    assert len(held.alerts) <= 0.05 * pairs
