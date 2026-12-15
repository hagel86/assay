"""The flags a finished eval trial carries, on the eval pages: a badge for each, from an
allowlist, in the trials table of its run and on the trial's page, where each one the app
knows says what it means.
"""

from __future__ import annotations

import html
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_edit_statement import TASK_ID
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, badges, build, flat, served, shown
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    _cells,
    make_run,
    make_trial,
    review_app,
    trial_path,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.flags import MEANINGS
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web.app import WebApp

FLAGGED = "flagged-2026-12-10"
UNKNOWN = "a_flag_the_harness_never_sets"
# Every flag the harness sets on a trial: the grader's three and the trial's six.
SET_BY_THE_HARNESS = (
    "tests_modified",
    "protected_dropped",
    "grade_unstable",
    "log_truncated",
    "egress_denied",
    "provider_limit_seen",
    "provider_error_seen",
    "usage_unknown",
    "token_budget_exceeded",
)
# The epoch each trial of the sample run is at: one flag each, then two together, then one the
# harness never sets; and a trial of another task with none.
AT = {flag: epoch for epoch, flag in enumerate(SET_BY_THE_HARNESS)}
AT.update({"tests_modified token_budget_exceeded": 9, UNKNOWN: 10, "none": 11})


def _flagged(root: Path, monkeypatch: pytest.MonkeyPatch) -> WebApp:
    """The review app over a catalog that holds one finished run whose trials carry flags: each
    flag the harness sets, two together, one it never sets, and none."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    eval_config = load_eval_config(write_eval_config(root))
    with FileCatalog(root / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, FLAGGED, (ARM_A,), status="finished")
        for flags, epoch in AT.items():
            task = OTHER if flags == "none" else TASK_ID
            carried = [] if flags == "none" else flags.split(" ")
            make_trial(store, FLAGGED, ARM_A, task, Outcome.PASSED, epoch=epoch, flags=carried)
    return review_app(root, eval_config)


def _served(app: WebApp) -> Iterator[Site]:
    with served(app) as running:
        yield running


@pytest.fixture
def flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    yield from _served(_flagged(tmp_path, monkeypatch))


def _trial(epoch: int) -> str:
    return trial_path(FLAGGED, ARM_A, TASK_ID, epoch)


def test_the_trials_table_shows_each_flag_as_a_badge_from_the_allowlist(flagged: Site) -> None:
    page = flagged.get(f"/eval/run/{FLAGGED}")
    body = flat(page.text)

    assert "<th>Statement</th><th>Cost</th><th>Flags</th></tr></thead>" in body
    rows = _cells(page.text, "<h2>Trials</h2>")
    # each row's last cell says its flags, as text; by epoch, since the order is the store's
    assert {row[2]: row[-1] for row in rows} == {str(epoch): flags for flags, epoch in AT.items()}
    for flag in SET_BY_THE_HARNESS:
        assert f"<td>{badges('trial_flag', flag)}</td>" in body, flag
    both = badges("trial_flag", "tests_modified", "token_budget_exceeded")
    assert f"<td>{both}</td>" in body
    # A flag outside the allowlist gets the neutral badge, and its name is its text and never
    # a class.
    neutral = f'<span class="badge badge-trial_flag-neutral">{UNKNOWN}</span>'
    assert f"<td>{neutral}</td>" in body


def test_a_trial_s_flags_are_badges_on_its_page_each_with_what_it_means(flagged: Site) -> None:
    page = flagged.get(_trial(AT["tests_modified token_budget_exceeded"]))
    body = flat(page.text)

    flags = ("tests_modified", "token_budget_exceeded")
    shown_badges = badges("trial_flag", *flags)
    assert f"<h2>Flags</h2><p>{shown_badges}</p>" in body
    notes = "".join(f"<li><code>{flag}</code> {shown(MEANINGS[flag])}</li>" for flag in flags)
    assert notes in body  # one line after the other, nothing between


def test_the_page_says_a_capped_trial_s_outcome_may_be_the_cap_s_and_not_the_model_s(
    flagged: Site,
) -> None:
    page = flagged.get(_trial(AT["token_budget_exceeded"]))

    text = html.unescape(page.text)
    assert f"<h2>Flags</h2><p>{badges('trial_flag', 'token_budget_exceeded')}</p>" in flat(
        page.text
    )
    assert "Its outcome may reflect the cap and not the model." in text


def test_the_page_says_what_tests_modified_means_and_that_it_is_no_fault(flagged: Site) -> None:
    page = flagged.get(_trial(AT["tests_modified"]))

    text = html.unescape(page.text)
    # what happened: the agent's patch changed test files, and the grader set the change aside
    for said in (
        "The agent's patch changed files under the test paths.",
        "The grader left those changes out",
        "the task's own tests",
    ):
        assert said in text, said
    # and why it stands on a trial that passed
    assert "set whether the trial passed or failed" in text


def test_a_flag_the_app_does_not_know_is_a_neutral_badge_and_says_it_has_no_meaning(
    flagged: Site,
) -> None:
    page = flagged.get(_trial(AT[UNKNOWN]))
    body = flat(page.text)

    neutral = f'<span class="badge badge-trial_flag-neutral">{UNKNOWN}</span>'
    assert f"<h2>Flags</h2><p>{neutral}</p>" in body
    assert f"<li><code>{UNKNOWN}</code> is not a flag this app knows the meaning of.</li>" in body


def test_a_trial_with_no_flag_says_so(flagged: Site) -> None:
    page = flagged.get(trial_path(FLAGGED, ARM_A, OTHER, AT["none"]))

    assert "<h2>Flags</h2><p>No flag is set on this trial.</p>" in flat(page.text)


def test_every_flag_the_harness_sets_has_a_meaning() -> None:
    # The allowlist is the meanings: a flag with a meaning is one the badge may name, and one
    # without gets the neutral badge. The list of what the harness sets is held here, so that a
    # flag added to the harness and not to the allowlist fails this test.
    assert set(SET_BY_THE_HARNESS) <= set(MEANINGS)
    for flag in SET_BY_THE_HARNESS:
        meaning = MEANINGS[flag]
        assert meaning == meaning.strip() and meaning.endswith("."), flag
