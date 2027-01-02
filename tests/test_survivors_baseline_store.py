"""The survivors the mutation gate named in the eval store's INSERT and the runner's egress
gate (PR #319).

``run_eval`` refuses a run whose firewall preflight shows the host listener reachable, and
says that refusal word for word; the store's ``create_run`` carries the baseline's record
and hands the row on.

The gate named three more mutants of ``create_run`` this file deliberately holds no test
for, because no input can tell them from the original: SQLite matches a column's name and
a keyword whatever their case, the migrations build ``eval_runs`` with every column under
its lower-case name, and the written row is read back by position, never by a column's
name. Verified on 19 Dec 2026 against the schema of migrations 0020:

- ``assay.eval.store.xǁEvalStoreǁcreate_run__mutmut_16``: the column list's
  ``assay_version, config_hash_no_budget, token_cap_rule, setup_hash`` spelled in capitals
  names the same four columns.
- ``assay.eval.store.xǁEvalStoreǁcreate_run__mutmut_18``: the column list's
  ``baseline_json`` spelled in capitals names the same column.
- ``assay.eval.store.xǁEvalStoreǁcreate_run__mutmut_20``: the statement's ``VALUES`` and
  its ``NULL`` spelled in lower case are the same keywords.
"""

from __future__ import annotations

from pathlib import Path

from test_eval_run import _seed_env

from assay.eval.run import RunOutcome, run_eval
from assay.testing.fake_sandbox import FakeBackend

# The refusal the egress gate says when the probe shows the host listener reachable.
REFUSAL = "egress firewall preflight failed: host listener is reachable"


def test_a_failed_preflight_refuses_the_run_whole_before_any_trial(tmp_path: Path) -> None:
    """A preflight that reports the host listener reachable refuses the run before a trial:
    exit 1, nothing planned run, the whole outcome said, and the refusal word for word — a
    word wrapped in XX is not the refusal the gate says.

    Kills ``assay.eval.run.x__egress_refusal__mutmut_9``: the refusal is compared whole, in
    the outcome's message.
    """
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    probed: list[str] = []

    def preflight(image: str) -> bool:
        probed.append(image)
        return False

    sandbox = FakeBackend(script=[])
    out = run_eval(cfg, epochs=1, sandbox=sandbox, trees=trees, egress_preflight=preflight)

    assert out == RunOutcome(
        exit_code=1,
        run_id=None,
        status="failed",
        planned_trials=2,
        completed_trials=0,
        arms=("arm-a", "arm-b"),
        backend="docker",
        message=REFUSAL,
    )
    assert len(probed) == 1 and probed[0]
    assert sandbox.calls == []
