"""The rule a run's per-trial token cap is counted by, as the run records it.

The cap has been counted by two rules. Until PR #271 every token counted as one; since then a
token read from the provider's cache counts as a tenth of one. No run said which rule it was
planned under, so a run's page could only state the rule of the day as the rule of every run.
A run planned now records its rule by name; one recorded before the column existed reads none,
and a resume keeps what the run stored. Nothing else of a run moves: no hash, no blob and no
fingerprint.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from test_edit_statement import TASK_ID
from test_eval_run import _adapter_factory, _interrupted_run, _seed_env
from test_eval_run_outcomes import _graded, _passes, _resume
from test_web_app import TOKEN, TOKEN_ENV, Site, build, flat, served, shown
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    HASH,
    _text,
    make_trial,
    review_app,
    write_eval_config,
)

from assay.catalog import migrations
from assay.catalog.store import FileCatalog
from assay.eval.config import config_hash_without_budget, eval_config_hash, load_eval_config
from assay.eval.run import run_eval
from assay.eval.store import EvalArm, EvalStore
from assay.eval.tasks import select_tasks, task_set_hash
from assay.eval.types import EvalConfig, arm_fingerprint, canonical_json, prompt_hash
from assay.types import Outcome
from assay.web.app import WebApp

RULE = "cache_read_tenth"  # the rule a run is planned under: a cache read counts a tenth of one
STRANGER = "cache_read_fifth"  # a rule this app knows no words of, as a newer assay might record
CAP = 600_000
CAPPED = '{"max_tokens_per_trial": 600000}'
WORDS = "a token read from the provider's cache counts as a tenth of one"
UNRECORDED = "rule not recorded (made before PR #271)"
UNKNOWN = f"{STRANGER} is not a token-cap rule this app knows the words of"
NOT_ENFORCED = "600000 (not enforced: this backend counts no tokens)"
RULES = [RULE, None, STRANGER]


def _planned(tmp_path: Path, *, cap: int | None = None) -> tuple[EvalConfig, str]:
    """A finished run of one task and two arms, planned and run by ``run_eval``, its budget
    with a per-trial cap of ``cap`` where one is given. Its config and its id."""
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    if cap is not None:
        cfg = replace(cfg, budget=replace(cfg.budget, max_tokens_per_trial=cap))
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
    )
    assert out.exit_code == 0 and out.run_id is not None
    return cfg, out.run_id


def _kept(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    run_id: str,
    *,
    rule: str | None,
    budget_json: str = "{}",
    backend: str = "docker",
) -> None:
    """A finished run of one arm over TASK_ID, its trial passed, given straight to the store —
    as a fixture's run is, and not planned by ``run_eval`` — under ``rule``, the budget block
    ``budget_json`` and the sandbox backend ``backend``."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(canonical_json(config).encode("utf-8")),
        task_set_hash=HASH,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend=backend,
        budget_json=budget_json,
        assay_version="0.1.0",
        token_cap_rule=rule,
    )
    store.add_arm(EvalArm(run_id, ARM_A, HASH, "fake", "1.0", None, None, "m1", "{}"))
    store.set_run_status(run_id, "finished")
    make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)


def _app(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rule: str | None,
    budget_json: str = "{}",
    backend: str = "docker",
) -> WebApp:
    """The review app over a catalog that holds one run, ``capped``, stored as ``_kept`` takes
    one under ``rule``, the budget block ``budget_json`` and the sandbox backend ``backend``."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    eval_config = load_eval_config(write_eval_config(root))
    with FileCatalog(root / CATALOG) as catalog:
        _kept(
            EvalStore(catalog),
            catalog,
            eval_config,
            "capped",
            rule=rule,
            budget_json=budget_json,
            backend=backend,
        )
    return review_app(root, eval_config)


def _term(app: WebApp, run_id: str = "capped") -> str:
    """What the run's page writes in its term "Token cap per trial": the inside of the term's
    ``dd``, as the page holds it, entities and all."""
    with served(app) as running:
        return _term_of(running, run_id)


def _term_of(running: Site, run_id: str) -> str:
    page = running.get(f"/eval/run/{run_id}")

    assert page.status == 200
    found: list[str] = re.findall(r"<dt>Token cap per trial</dt><dd>(.*?)</dd>", flat(page.text))
    (term,) = found
    return term


# --- what a run records -------------------------------------------------------------------------


def test_a_run_planned_now_records_the_rule_its_cap_is_counted_by(tmp_path: Path) -> None:
    cfg, run_id = _planned(tmp_path)
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        by_id = store.get_run(run_id)
        (listed,) = store.list_runs()
        of_status = store.run_status(run_id).run

    assert by_id is not None
    assert [one.token_cap_rule for one in (by_id, listed, of_status)] == [RULE] * 3


def test_the_rule_moves_no_hash_and_stands_in_no_blob_and_no_fingerprint(tmp_path: Path) -> None:
    """The rule is the run's own fact and no part of what the run is: the hashes are over the
    config, the prompt and the tasks as they were, the blob the run keeps is the config it was
    given, and an arm's fingerprint is what it was."""
    cfg, run_id = _planned(tmp_path)
    with FileCatalog(cfg.catalog_path()) as cat:
        run = EvalStore(cat).get_run(run_id)
        assert run is not None
        arms = EvalStore(cat).arms(run_id)
        kept = cat.get_blob(run.config_blob)
        tasks = select_tasks(cat, cfg).tasks

    assert run.config_hash == eval_config_hash(cfg)
    assert run.config_hash_no_budget == config_hash_without_budget(cfg)
    assert (run.prompt_hash, run.task_set_hash) == (prompt_hash(cfg.prompt), task_set_hash(tasks))
    assert kept == canonical_json(cfg).encode("utf-8"), "the config as it was given"
    assert b"token_cap_rule" not in kept and RULE.encode() not in kept
    assert [arm.fingerprint for arm in arms] == [
        arm_fingerprint(cfg, arm, bundle_digest=None) for arm in cfg.arms
    ]


def test_the_store_keeps_the_rule_a_run_is_given_and_none_where_none_is_given(
    tmp_path: Path,
) -> None:
    """Given straight to the store, a run keeps the rule it is given — whatever its name, one
    this app knows no words of among them — and records none where none is given."""
    given = {"recorded": RULE, "stranger": STRANGER, "bare": None}
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        for run_id, rule in given.items():
            store.create_run(
                run_id=run_id,
                config_hash="h",
                config_blob="h",
                task_set_hash="h",
                prompt_hash="h",
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
                token_cap_rule=rule,
            )
        kept = {run.run_id: run.token_cap_rule for run in store.list_runs()}
        again = [store.get_run(run_id) for run_id in given]

    assert kept == given
    assert [run.token_cap_rule for run in again if run is not None] == list(given.values())


def test_a_run_stored_before_the_rule_was_recorded_loads_and_reads_unrecorded(
    tmp_path: Path,
) -> None:
    """A catalog of the fourteenth schema, holding a run, opens and is brought to the latest;
    the run is as it was recorded — nothing is invented for the column that was not there to
    fill — and reads unrecorded by every way a run is read."""
    old = tmp_path / "v14"
    old.mkdir()
    conn = sqlite3.connect(old / "catalog.sqlite")
    for _, script in migrations._migrations()[:14]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 14")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version, config_hash_no_budget) VALUES ('run-old', '2026-12-10T00:00:00+00:00', "
        "NULL, 'running', 'h', 'h', 'h', 'h', 11, 'docker', '{}', '0.1.0', 'nb')"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old) as cat:
        with cat.transaction() as opened:
            assert opened.execute("PRAGMA user_version").fetchone()[0] == 19
            assert [
                (row[1], row[2], row[3])
                for row in opened.execute("PRAGMA table_info(eval_runs)")
                if row[1] == "token_cap_rule"
            ] == [("token_cap_rule", "TEXT", 0)], "a column of text that may be empty"
        store = EvalStore(cat)
        by_id = store.get_run("run-old")
        (listed,) = store.list_runs()
        of_status = store.run_status("run-old").run
        # and a run made after the upgrade records its rule, beside the old one
        store.create_run(
            run_id="run-new",
            config_hash="h2",
            config_blob="h2",
            task_set_hash="h2",
            prompt_hash="h2",
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            token_cap_rule=RULE,
        )
        made = store.get_run("run-new")

    assert by_id is not None and made is not None
    assert [one.token_cap_rule for one in (by_id, listed, of_status)] == [None] * 3
    assert (by_id.config_hash, by_id.config_hash_no_budget, by_id.budget_json) == ("h", "nb", "{}")
    assert made.token_cap_rule == RULE


@pytest.mark.parametrize("stored", [STRANGER, None], ids=["another rule", "none"])
def test_a_resume_keeps_the_rule_the_run_stored(tmp_path: Path, stored: str | None) -> None:
    """A run stores the rule it was planned under, and a resume writes none over it: not this
    assay's rule over a run another rule planned, and not this assay's rule over a run that
    recorded none, whose finished trials ran under whichever rule was the day's."""
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    with FileCatalog(cfg.catalog_path()) as cat:
        planned = EvalStore(cat).get_run(run_id)
        assert planned is not None and planned.token_cap_rule == RULE, "planned under this assay"
        with cat.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET token_cap_rule = ? WHERE run_id = ?", (stored, run_id)
            )
    out = _resume(cfg, trees, run_id)
    with FileCatalog(cfg.catalog_path()) as cat:
        resumed = EvalStore(cat).get_run(run_id)

    assert out.status == "finished"
    assert resumed is not None and resumed.token_cap_rule == stored


def test_a_run_planned_under_this_assay_has_its_page_say_the_rule_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From planning to the page: the rule ``run_eval`` records is one the page knows the
    words of, and the page says them for that run."""
    cfg, run_id = _planned(tmp_path, cap=CAP)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    with served(review_app(tmp_path, cfg)) as running:
        said = _term_of(running, run_id)

    assert _text(said) == f"600000 ({WORDS})"


# --- what a run's page says of it ---------------------------------------------------------------


def test_a_run_page_says_the_rule_the_run_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch, rule=RULE, budget_json=CAPPED)

    assert _text(_term(app)) == f"600000 ({WORDS})"


def test_a_run_page_says_of_a_run_that_recorded_no_rule_that_none_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch, rule=None, budget_json=CAPPED)

    assert _text(_term(app)) == f"600000 ({UNRECORDED})"


def test_a_run_page_names_a_rule_it_knows_no_words_of_and_invents_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch, rule=STRANGER, budget_json=CAPPED)

    assert _text(_term(app)) == f"600000 ({UNKNOWN})"


def test_a_rule_s_name_is_shown_as_text_whatever_it_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = '<img src=x onerror="alert(1)">'
    app = _app(tmp_path, monkeypatch, rule=hostile, budget_json=CAPPED)
    term = _term(app)

    assert hostile not in term, "the name is shown as text and is never read as markup"
    assert term == (
        f"600000 ({shown(hostile)} is not a token-cap rule this app knows the words of)"
    )


@pytest.mark.parametrize("rule", RULES, ids=["recorded", "not recorded", "not known"])
def test_on_the_backend_that_counts_no_tokens_the_cap_is_said_not_enforced_whatever_the_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str | None
) -> None:
    """The OpenShell backend meters nothing, so the cap a run wrote is not held there: the page
    must not say how the gateway counts, recorded or not, when no gateway counts."""
    app = _app(tmp_path, monkeypatch, rule=rule, budget_json=CAPPED, backend="openshell")

    assert _text(_term(app)) == NOT_ENFORCED


@pytest.mark.parametrize("rule", RULES, ids=["recorded", "not recorded", "not known"])
def test_a_run_that_set_no_cap_says_none_whatever_its_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str | None
) -> None:
    app = _app(tmp_path, monkeypatch, rule=rule)

    assert _text(_term(app)) == "none"
