"""What the report says of a harness whose version nobody recorded: an arm's line names the
harness and says its version is unknown, and the JSON holds none for it. Nothing else of the
report moves."""

from __future__ import annotations

import json
import re
from dataclasses import replace

from test_eval_report_rendering import _BARE, _FULL, _report

from assay.eval.report import render_json, render_text

_UNKNOWN = "version unknown"
# A value a line closes on an empty place: "harness=claude )", where a version should stand.
_CLOSED_ON_NOTHING = re.compile(r"harness=\S+ \)")


def _arm_line(text: str) -> str:
    (line,) = [one for one in text.splitlines() if one.startswith("Arm: ")]
    return line


def test_an_arm_whose_harness_recorded_no_version_says_so_on_its_line() -> None:
    text = render_text(_report(replace(_FULL, arm_id="bare", harness_version="")))
    assert _arm_line(text) == f"Arm: bare (model=sonnet-4, harness=claude {_UNKNOWN})"


def test_an_arm_whose_harness_recorded_a_version_keeps_saying_it() -> None:
    # The control: where a version was recorded the line is as it was.
    text = render_text(_report(_FULL))
    assert _arm_line(text) == "Arm: sonnet (model=sonnet-4, harness=claude 2.1.3)"


def test_the_rest_of_the_text_is_what_a_version_changes_not() -> None:
    # The arm's line alone differs between the two reports: every other line is the same, the
    # arm's id aside.
    unknown = render_text(_report(replace(_FULL, harness_version=""))).splitlines()
    known = render_text(_report(_FULL)).splitlines()
    assert len(unknown) == len(known)
    differing = [(was, now) for was, now in zip(known, unknown, strict=True) if was != now]
    assert differing == [
        (
            "Arm: sonnet (model=sonnet-4, harness=claude 2.1.3)",
            f"Arm: sonnet (model=sonnet-4, harness=claude {_UNKNOWN})",
        )
    ]


def test_the_json_holds_no_version_for_a_harness_that_recorded_none() -> None:
    (arm,) = json.loads(render_json(_report(replace(_FULL, harness_version=""))))["arms"]
    assert arm["harness_version"] is None


def test_the_json_keeps_a_version_a_harness_recorded() -> None:
    (arm,) = json.loads(render_json(_report(_FULL)))["arms"]
    assert arm["harness_version"] == "2.1.3"


def test_an_arm_s_line_leaves_nothing_empty_before_its_bracket_whatever_was_recorded() -> None:
    # The unrecorded case printed "harness=claude )": the harness's name, a space, the bracket.
    for arm in (_FULL, replace(_FULL, harness_version=""), _BARE):
        for line in render_text(_report(arm)).splitlines():
            assert _CLOSED_ON_NOTHING.search(line) is None
