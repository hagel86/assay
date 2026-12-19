"""The runs whose token caps are not all counted by one recorded rule, as the compare page and
the trends page name them.

A run records the rule its per-trial token cap is counted by (``eval_runs.token_cap_rule``), or
none where it was planned before rules were recorded. Where every capped run on a page recorded
one rule, the page says nothing of the rule. Where one recorded none, the page names it; where
two recorded different rules, the page names each rule with the runs that recorded it. A cap
that no backend counts is passed over: the OpenShell backend meters nothing.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    HOSTILE,
    PAIR,
    _after,
    _compare_path,
    make_run,
    make_trial,
    paired,
    site,
)
from test_web_eval_trends import FIRST, TREND, _shown

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web import charts

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired, site)

RULE = "cache_read_tenth"  # the rule a run is planned under
STRANGER = "cache_read_fifth"  # a rule this app knows no words of, as a newer assay might record
HALF = "cache_read_half"  # another such
WORDS = "a token read from the provider's cache counts as a tenth of one"
CAPPED = '{"max_tokens_per_trial": 500}'
KEPT = "kept-2026-12-10"  # a capped run that recorded the rule
OLD = "old-2026-12-10"  # a capped run that recorded no rule
LATER = "later-2026-12-11"  # another capped run, made a day after
SHELL = "shell-2026-12-11"  # a capped run on the backend that counts no tokens
# and no more: a run records none from before runs recorded their rule, whatever rule it ran
# under — under the rule PR #271 set as under the one before it — so the note cannot date it
UNRECORDED = "The token-cap rule is not recorded"
DIFFERS = "The token-cap rule differs"
TITLED = (
    f'<h3>{charts.TIMELINE_TITLE}</h3>\n<svg role="img"'  # the timeline's title, then its chart
)


def _capped(
    store: EvalStore,
    catalog: FileCatalog,
    config: Any,
    run_id: str,
    arms: tuple[str, ...],
    rule: str | None,
    **given: Any,
) -> None:
    """A finished run of ``arms``, its budget setting a per-trial token cap and each arm's
    trial passed, stored under ``rule`` — the rule its cap is counted by, or none where ``rule``
    is none; ``given`` name its task set, its prompt and its sandbox backend."""
    made: dict[str, Any] = {"status": "finished", "budget_json": CAPPED}
    made.update(given)
    make_run(store, catalog, config, run_id, arms, **made)
    for arm in arms:
        make_trial(store, run_id, arm, TASK_ID, Outcome.PASSED)
    with catalog.transaction() as conn:
        conn.execute("UPDATE eval_runs SET token_cap_rule = ? WHERE run_id = ?", (rule, run_id))


def _stored(
    tmp_path: Path, runs: list[tuple[str, tuple[str, ...], str | None, dict[str, Any]]]
) -> None:
    """Store the ``runs`` — each its id, its arms, the rule it recorded and what else it was
    made with — through the site's catalog, under the config the site serves."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        for run_id, arms, rule, given in runs:
            _capped(store, catalog, config, run_id, arms, rule, **given)


def _tided(tmp_path: Path, *runs: tuple[str, str | None]) -> None:
    """A cohort of capped runs of one arm, each made a day after the one before it — ``runs``,
    each its id and the rule it recorded — of the trend cohort, under the site's own config."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    clock = FakeClock(FIRST)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as catalog:
        store = EvalStore(catalog)
        for run_id, rule in runs:
            _capped(store, catalog, config, run_id, (ARM_A,), rule, task_set=TREND, prompt=TREND)
            clock.advance(timedelta(days=1))


def _between(page: str, after: str, before: str) -> str:
    """What the page holds between two marks, the marks left out; a page that has no ``after``
    fails the test."""
    return _after(page, after).removeprefix(after).partition(before)[0]


def _cap_note(page: str) -> str:
    """A compare page's note on the token-cap rule: what stands between the picker and the
    cohort header — one flagged paragraph, or nothing."""
    return _between(page, "</form>\n", "<h2>Cohort</h2>")


def _trend_note(page: str) -> str:
    """A trends page's note on the token-cap rule: what stands between the Timeline heading and
    the chart's title — one flagged paragraph, or nothing."""
    return _between(page, "<h2>Timeline</h2>\n", "<h3>")


def flagged(said: str) -> str:
    """A note as each page flags it: the words as a page holds them, escaped."""
    return f'<p class="flag">{shown(said)}</p>\n'


def _unknown(rule: str) -> str:
    """How a page names a rule it knows no words of."""
    return f"{rule} is not a token-cap rule this app knows the words of"


# --- the compare page -------------------------------------------------------------------------


def test_compare_names_the_capped_run_that_recorded_no_rule_beside_one_that_did(
    paired: Site, tmp_path: Path
) -> None:
    """A page holding a capped run that recorded its rule and one that recorded none says of
    the second that it recorded none, naming it and nothing else."""
    _stored(tmp_path, [(KEPT, (ARM_A,), RULE, {}), (OLD, (ARM_A,), None, {})])

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{OLD}:{ARM_A}")).text

    assert _cap_note(page) == flagged(f"{UNRECORDED} for {OLD}.")


def test_compare_names_each_capped_run_that_recorded_no_rule(paired: Site, tmp_path: Path) -> None:
    """Two capped runs that recorded no rule are both named, in the order their arms were
    chosen, joined by and."""
    _stored(
        tmp_path,
        [(KEPT, (ARM_A,), RULE, {}), (OLD, (ARM_A,), None, {}), (LATER, (ARM_B,), None, {})],
    )

    page = paired.get(_compare_path(f"{LATER}:{ARM_B}", f"{OLD}:{ARM_A}")).text

    assert _cap_note(page) == flagged(f"{UNRECORDED} for {LATER} and {OLD}.")


def test_compare_prints_no_note_where_every_capped_run_recorded_one_rule(
    paired: Site, tmp_path: Path
) -> None:
    """Two capped runs, both under one rule, beside a run that set no cap: nothing is said of
    the rule, and nothing stands between the picker and the cohort header."""
    _stored(tmp_path, [(KEPT, (ARM_A,), RULE, {}), (LATER, (ARM_B,), RULE, {})])

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{LATER}:{ARM_B}", f"{PAIR}:{ARM_A}")).text

    assert _cap_note(page) == ""


def test_compare_names_each_rule_and_the_runs_under_it_where_the_rules_differ(
    paired: Site, tmp_path: Path
) -> None:
    """Capped runs under two rules: each rule is said in its own words with the runs that
    recorded it — a rule the page knows no words of as that, and nothing invented — the two
    joined by and. A run is named once, how many of its arms are chosen."""
    _stored(tmp_path, [(KEPT, (ARM_A, ARM_B), RULE, {}), (LATER, (ARM_A,), STRANGER, {})])

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{LATER}:{ARM_A}", f"{KEPT}:{ARM_B}")).text

    assert _cap_note(page) == flagged(
        f"{DIFFERS}: {WORDS} ({KEPT}) and {_unknown(STRANGER)} ({LATER})."
    )


def test_compare_names_three_rules_first_to_last_joined_by_and(
    paired: Site, tmp_path: Path
) -> None:
    """Where capped runs recorded three rules, each is named with its runs: commas between, and
    before the last."""
    _stored(
        tmp_path,
        [(KEPT, (ARM_A,), RULE, {}), (LATER, (ARM_A,), STRANGER, {}), (OLD, (ARM_A,), HALF, {})],
    )

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{LATER}:{ARM_A}", f"{OLD}:{ARM_A}")).text

    assert _cap_note(page) == flagged(
        f"{DIFFERS}: {WORDS} ({KEPT}), {_unknown(STRANGER)} ({LATER}) and {_unknown(HALF)} ({OLD})."
    )


def test_compare_says_both_where_the_rules_differ_and_a_run_recorded_none(
    paired: Site, tmp_path: Path
) -> None:
    """Where capped runs recorded two rules and one recorded none, the one note says both: each
    rule with its runs, then the run that recorded none."""
    _stored(
        tmp_path,
        [(KEPT, (ARM_A,), RULE, {}), (LATER, (ARM_A,), STRANGER, {}), (OLD, (ARM_A,), None, {})],
    )

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{LATER}:{ARM_A}", f"{OLD}:{ARM_A}")).text

    assert _cap_note(page) == flagged(
        f"{DIFFERS}: {WORDS} ({KEPT}) and {_unknown(STRANGER)} ({LATER}). {UNRECORDED} for {OLD}."
    )


def test_a_cap_that_no_backend_counts_is_passed_over(paired: Site, tmp_path: Path) -> None:
    """The OpenShell backend holds no cap, so the rule a capped run on it recorded — or did not
    — counts for nothing: the run is not named, and is no reason to name another."""
    _stored(
        tmp_path,
        [(SHELL, (ARM_B,), None, {"backend": "openshell"}), (KEPT, (ARM_A,), RULE, {})],
    )

    beside = paired.get(_compare_path(f"{SHELL}:{ARM_B}", f"{KEPT}:{ARM_A}")).text
    alone = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{SHELL}:{ARM_B}")).text

    assert _cap_note(beside) == "" and _cap_note(alone) == ""


def test_a_run_met_a_second_time_does_not_end_the_reading_of_the_runs(
    paired: Site, tmp_path: Path
) -> None:
    """Both arms of a run that recorded its rule are chosen, and after them a run that recorded
    none: the note names the second all the same — the runs are read on past a run met again."""
    _stored(tmp_path, [(KEPT, (ARM_A, ARM_B), RULE, {}), (OLD, (ARM_A,), None, {})])

    page = paired.get(_compare_path(f"{KEPT}:{ARM_A}", f"{KEPT}:{ARM_B}", f"{OLD}:{ARM_A}")).text

    assert _cap_note(page) == flagged(f"{UNRECORDED} for {OLD}.")


def test_a_run_s_id_is_shown_as_text_in_the_cap_note(paired: Site, tmp_path: Path) -> None:
    """A run whose id holds markup is named as text, and never as markup."""
    hostile = f"old{HOSTILE}"
    _stored(tmp_path, [(hostile, (ARM_A,), None, {}), (KEPT, (ARM_A,), RULE, {})])

    page = paired.get(_compare_path(f"{hostile}:{ARM_A}", f"{KEPT}:{ARM_A}")).text

    assert HOSTILE not in page, "the id is shown as text and is never read as markup"
    assert _cap_note(page) == flagged(f"{UNRECORDED} for {hostile}.")


# --- the trends page ----------------------------------------------------------------------------


def test_trends_names_the_capped_run_that_recorded_no_rule(site: Site, tmp_path: Path) -> None:
    """The trends page of a cohort holding a capped run that recorded its rule and one that
    recorded none names the second, in the note that stands over the timeline."""
    _tided(tmp_path, (KEPT, RULE), (OLD, None))

    page = _shown(site)

    assert _trend_note(page) == flagged(f"{UNRECORDED} for {OLD}.")
    assert TITLED in page, "the timeline is drawn under its title"


def test_trends_names_each_rule_and_the_runs_under_it_where_the_rules_differ(
    site: Site, tmp_path: Path
) -> None:
    """Where the cohort's capped runs recorded two rules, the trends page says each with the
    runs that recorded it, in the order the runs were made."""
    _tided(tmp_path, (OLD, STRANGER), (KEPT, RULE), (LATER, RULE))

    page = _shown(site)

    assert _trend_note(page) == flagged(
        f"{DIFFERS}: {_unknown(STRANGER)} ({OLD}) and {WORDS} ({KEPT}, {LATER})."
    )


def test_trends_prints_no_note_where_every_capped_run_recorded_one_rule(
    site: Site, tmp_path: Path
) -> None:
    """Where every capped run of the cohort recorded one rule, nothing is said of it, and the
    timeline is drawn all the same."""
    _tided(tmp_path, (KEPT, RULE), (LATER, RULE))

    page = _shown(site)

    assert _trend_note(page) == ""
    assert TITLED in page
