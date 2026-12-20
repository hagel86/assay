"""The pages a human baseline reaches, pinned whole: the trends page's note on the
cohort's baselines — nothing where there are none, the singular with its link, the plural
for two, a set-aside baseline still counted — and the baseline run's own page, saying it
first under its title and showing its label and recorder escaped."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote_plus

import pytest
from test_edit_statement import TASK_ID
from test_web_app import Site
from test_web_eval_baseline import BY, LABEL, _baseline_id, _selection, _serve, baseline_site
from test_web_eval_pages import CATALOG

from assay.catalog.store import FileCatalog
from assay.eval.baseline import Entry, record_baseline
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (baseline_site,)

WHY = "replaced by the rerun"
DRAWN = '">Draw the baselines</a>.</p>\n'


def _cohort(tmp_path: Path) -> str:
    """The one cohort the site's catalog holds: its task set and its prompt, a colon
    between, as the trends page names it."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        (one, *_more) = EvalStore(catalog).list_runs()
    return f"{one.task_set_hash}:{one.prompt_hash}"


def _add_baseline(tmp_path: Path, *, label: str, by: str | None) -> str:
    """A baseline recorded over the site's own selection of its config's tasks, and its
    id."""
    config_path = tmp_path / "assay-eval.yaml"
    config = load_eval_config(config_path)
    selection = _selection(config_path)
    with FileCatalog(tmp_path / CATALOG) as catalog:
        return record_baseline(
            EvalStore(catalog),
            catalog,
            config,
            selection,
            (Entry(task_id=TASK_ID, passed=True, active_seconds=60.0),),
            label=label,
            by=by,
        )


def _note(page: str) -> str:
    """The baselines note of the trends page, whole: the one ``<p class="note">`` element
    the words ``Draw the baselines`` end."""
    at = page.index(DRAWN)
    return page[page.rindex("<p ", 0, at) : at + len(DRAWN)]


def test_a_cohort_with_no_baseline_says_nothing_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the cohort holds no baseline there is no note on it and no way to ask for
    one."""
    for site in _serve(tmp_path, monkeypatch, record=False):
        page = site.get(f"/eval/trends?cohort={_cohort(tmp_path)}&facet=model&fixed=fake").text
        assert "Draw the baselines" not in page
        assert "baseline of this cohort" not in page
        assert "baselines of this cohort" not in page


def test_the_note_names_one_baseline_and_links_to_draw_it(
    baseline_site: Site, tmp_path: Path
) -> None:
    """One baseline of the cohort is said in the singular and left out of the timeline, and
    the note links to the trends page asked for the baselines: the same cohort, facet and
    fixed value it was read by, with ``baselines=1``.

    Kills the mutants of the note's link:
    assay.web.eval_pages.x__baselines_note__mutmut_20 (the query built at all),
    assay.web.eval_pages.x__baselines_note__mutmut_22 and
    assay.web.eval_pages.x__baselines_note__mutmut_23 (the query's cohort name),
    assay.web.eval_pages.x__baselines_note__mutmut_25 and
    assay.web.eval_pages.x__baselines_note__mutmut_26 (its facet name),
    assay.web.eval_pages.x__baselines_note__mutmut_27 and
    assay.web.eval_pages.x__baselines_note__mutmut_28 (its fixed value's name),
    assay.web.eval_pages.x__baselines_note__mutmut_29 and
    assay.web.eval_pages.x__baselines_note__mutmut_30 (its baselines flag's name),
    assay.web.eval_pages.x__baselines_note__mutmut_31 (the flag's value), and
    assay.web.eval_pages.x__baselines_note__mutmut_33 (the query written into the link)."""
    cohort = _cohort(tmp_path)
    page = baseline_site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    quoted = quote_plus(cohort)
    assert _note(page) == (
        '<p class="note">1 baseline of this cohort is left out of the timeline. '
        f'<a href="/eval/trends?cohort={quoted}'
        '&amp;facet=model&amp;fixed=fake&amp;baselines=1">Draw the baselines</a>.</p>\n'
    )


def test_two_baselines_are_said_in_the_plural(baseline_site: Site, tmp_path: Path) -> None:
    """A second baseline of the cohort and the note says both in the plural, left out as a
    plural is.

    Kills the mutants of the note's plural wording:
    assay.web.eval_pages.x__baselines_note__mutmut_8,
    assay.web.eval_pages.x__baselines_note__mutmut_10 and
    assay.web.eval_pages.x__baselines_note__mutmut_11 (the plural ``s`` of ``baseline``),
    and assay.web.eval_pages.x__baselines_note__mutmut_15,
    assay.web.eval_pages.x__baselines_note__mutmut_18 and
    assay.web.eval_pages.x__baselines_note__mutmut_19 (the verb the plural takes)."""
    _add_baseline(tmp_path, label=LABEL, by=BY)
    cohort = _cohort(tmp_path)
    page = baseline_site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    quoted = quote_plus(cohort)
    assert _note(page) == (
        '<p class="note">2 baselines of this cohort are left out of the timeline. '
        f'<a href="/eval/trends?cohort={quoted}'
        '&amp;facet=model&amp;fixed=fake&amp;baselines=1">Draw the baselines</a>.</p>\n'
    )


def test_a_baseline_set_aside_is_counted_left_out_and_named_as_set_aside(
    baseline_site: Site, tmp_path: Path
) -> None:
    """A baseline that was set aside is still counted among the baselines left out of the
    timeline, and the note on what was set aside names it besides: both notes stand, one
    under the other, exactly as written."""
    baseline = _baseline_id(tmp_path)
    with FileCatalog(tmp_path / CATALOG) as catalog:
        EvalStore(catalog).supersede(baseline, reason=WHY)
    cohort = _cohort(tmp_path)
    quoted = quote_plus(cohort)
    page = baseline_site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    start = page.rindex("<p ", 0, page.index('">Draw superseded runs</a>.</p>\n'))
    assert page[start : page.index(DRAWN, start) + len(DRAWN)] == (
        '<p class="note">1 superseded run of this cohort is left out of the timeline. '
        f'<a href="/eval/trends?cohort={quoted}'
        '&amp;facet=model&amp;fixed=fake&amp;superseded=1">Draw superseded runs</a>.</p>\n'
        '<p class="note">1 baseline of this cohort is left out of the timeline. '
        f'<a href="/eval/trends?cohort={quoted}'
        '&amp;facet=model&amp;fixed=fake&amp;baselines=1">Draw the baselines</a>.</p>\n'
    )


def test_the_baseline_run_s_page_says_it_first_under_its_title(
    baseline_site: Site, tmp_path: Path
) -> None:
    """A baseline's own page keeps its title and its way back to the comparison, and says
    that the run is a baseline first of all after them.

    Kills assay.web.eval_pages.x__run_page__mutmut_151: there the note is added to the
    page's head, not set in place of it."""
    baseline = _baseline_id(tmp_path)
    page = baseline_site.get(f"/eval/run/{baseline}").text
    warning = '<p class="warning">This run is a human baseline.</p>\n'
    start = page.index('<a href="/eval/compare">Compare arms</a>\n')
    assert page[start : page.index(warning, start) + len(warning)] == (
        f'<a href="/eval/compare">Compare arms</a>\n<h1>Run {baseline}</h1>\n{warning}'
    )


def test_what_the_label_and_the_recorder_hold_the_page_shows_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A baseline's label and recorder are data, not markup: its page says them escaped —
    ``<`` as ``&lt;``, ``&`` as ``&amp;``, a quote as ``&quot;`` — and no angle bracket of
    theirs survives into the page. This pins the words the note is added to; no mutant of
    the list is named to it."""
    for site in _serve(tmp_path, monkeypatch, record=False):
        baseline = _add_baseline(tmp_path, label='a <b>bold</b> & "odd" label', by="hana & <co>")
        page = site.get(f"/eval/run/{baseline}").text
        start = page.index('<p class="warning">This run is a human baseline.</p>\n')
        assert page[start : page.index("<dt>Recorded at</dt>", start)] == (
            '<p class="warning">This run is a human baseline.</p>\n'
            "<dl>\n"
            "<dt>Label</dt><dd>a &lt;b&gt;bold&lt;/b&gt; &amp; &quot;odd&quot; label</dd>\n"
            "<dt>Recorded by</dt><dd>hana &amp; &lt;co&gt;</dd>\n"
        )
        assert "<b>bold" not in page
