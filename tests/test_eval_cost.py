"""The cost a harness reports for a trial: read from the log the run kept, shown per trial and
per arm, in the report and on the run's page.

The figures are the harness's own. Claude Code's line of result carries ``total_cost_usd``, its
estimate of what the trial spent at the model's list price; Assay prices nothing itself and
computes no figure but sums and means over what the harness said.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_edit_statement import TASK_ID
from test_eval_report import _HASH, assert_prices_nothing_of_its_own
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, flat, served, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    _cells,
    make_run,
    make_trial,
    review_app,
    write_eval_config,
)
from test_web_eval_pages import (
    site as site,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.cost import cost_in_log, trial_costs
from assay.eval.report import build_report, render_json, render_text
from assay.eval.store import EvalArm, EvalStore, EvalTrial
from assay.types import Outcome
from assay.web.app import WebApp

RUN = "measured-2026-12-10"
NO_PASS = "no-pass"  # an arm whose trials that have a cost none passed


def _result(cost: Any = 0.4213, **more: Any) -> dict[str, Any]:
    """Claude Code's line of result, as its documentation writes it."""
    return {
        "type": "result",
        "subtype": "success",
        "uuid": "9a4b0c7e-5b1e-4a4b-9a57-52d4b9b3f4c1",
        "session_id": "6f2b1f10-9f1f-4e6e-9a3f-2d1c2a7e8b9d",
        "duration_ms": 110_400,
        "duration_api_ms": 99_100,
        "is_error": False,
        "num_turns": 7,
        "result": "Fixed the retry.",
        **({"total_cost_usd": cost} if cost is not None else {}),
        "usage": {
            "input_tokens": 30,
            "output_tokens": 150,
            "cache_creation_input_tokens": 30_371,
            "cache_read_input_tokens": 576_327,
        },
        "modelUsage": {
            "claude-haiku-4-5": {
                "inputTokens": 30,
                "outputTokens": 150,
                "cacheReadInputTokens": 576_327,
                "cacheCreationInputTokens": 30_371,
                "costUSD": 0.4213,
                "contextWindow": 200_000,
            }
        },
        "permission_denials": [],
        **more,
    }


def _stream(*lines: dict[str, Any]) -> bytes:
    """A stream-json log: one JSON object to a line, the result the last."""
    return "".join(json.dumps(one) + "\n" for one in lines).encode("utf-8")


_STREAM = _stream(
    {
        "type": "system",
        "subtype": "init",
        "session_id": "6f2b1f10-9f1f-4e6e-9a3f-2d1c2a7e8b9d",
        "model": "claude-haiku-4-5",
        "tools": ["Bash", "Read", "Edit"],
    },
    {
        "type": "assistant",
        "uuid": "a1d2f1c0-9c1f-4b9b-8c6f-2a6f7c0d1e2f",
        "session_id": "6f2b1f10-9f1f-4e6e-9a3f-2d1c2a7e8b9d",
        "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-4-5", "content": []},
    },
    _result(),
)


# --- reading the log ------------------------------------------------------------------------------


def test_the_cost_is_read_from_the_line_of_result_in_the_log_the_run_kept() -> None:
    assert cost_in_log(_STREAM.decode("utf-8")) == 0.4213


def test_a_log_that_is_one_json_object_as_the_json_format_prints_it_is_read() -> None:
    pretty = json.dumps(_result(1.5), indent=2)

    assert cost_in_log(pretty) == 1.5


def test_a_log_with_no_cost_in_its_result_is_no_cost() -> None:
    without = _stream({"type": "system", "subtype": "init"}, _result(None))
    plain = "cloned the tree\nfixed the retry\n"

    assert cost_in_log(without.decode("utf-8")) is None
    assert cost_in_log(plain) is None
    assert cost_in_log("") is None


@pytest.mark.parametrize(
    "cost",
    [-0.5, "0.42", True, None, [0.42], float("nan"), float("inf")],
)
def test_a_cost_that_is_no_amount_of_money_is_no_cost(cost: Any) -> None:
    # True is an int in Python; NaN and infinity are floats. None of them is an amount.
    assert cost_in_log(_stream(_result(cost)).decode("utf-8")) is None


@pytest.mark.parametrize(
    "text",
    [
        _STREAM.decode("utf-8")[:200],  # cut inside a line
        '{"type":"result","total_cost_usd":0.4',  # cut inside the figure
        '{"type":"result","total_cost_usd":0.42,}',  # a comma too many
        "not json at all\n{\n",
        "\n\n\n",
        "\x00\x01\x02",
    ],
)
def test_a_malformed_log_is_no_cost_and_raises_nothing(text: str) -> None:
    assert cost_in_log(text) is None


def test_what_the_harness_said_last_is_what_counts() -> None:
    # A stream holds one line of result; were there more than one, the last is the trial's.
    again = _stream(_result(0.1), {"type": "assistant"}, _result(0.9), _result(0.25))
    followed = _stream(_result(0.7)) + b"the sandbox said goodbye\n"

    assert cost_in_log(again.decode("utf-8")) == 0.25
    assert cost_in_log(followed.decode("utf-8")) == 0.7


def test_a_cost_too_large_for_a_float_is_no_cost_and_raises_nothing() -> None:
    # json reads a number of any size; a float holds none of 10**400, and no sum could either.
    assert cost_in_log('{"type":"result","total_cost_usd":' + "9" * 400 + "}") is None


def test_a_log_nested_deeper_than_a_json_reader_reads_is_no_cost_and_raises_nothing() -> None:
    # An agent may echo a structure of any depth; a line the reader cannot read is passed by.
    deep = '{"a":' + "[" * 10_000 + "]" * 10_000 + ',"total_cost_usd":0.5}'

    assert cost_in_log(deep) is None


@pytest.mark.parametrize(
    "line",
    [
        '{"usage": {"total_cost_usd": 0.5}}',  # the key, held under another
        '["total_cost_usd"]',
        '"total_cost_usd"',
        '{"type": "result", "total_cost_usd_seen": true}',
    ],
)
def test_a_line_that_spells_the_key_and_does_not_hold_it_is_no_cost(line: str) -> None:
    assert cost_in_log(line) is None
    assert cost_in_log(f'{{"type": "assistant"}}\n{line}\n') is None


def test_a_negative_zero_is_read_as_zero() -> None:
    # -0.0 is 0 or more as Python reads it, and it would carry its minus onto the page.
    found = cost_in_log('{"type":"result","total_cost_usd":-0.0}')

    assert found == 0.0 and math.copysign(1.0, found) == 1.0


def test_a_log_that_is_no_utf8_is_read_for_all_that_is_text_in_it(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "cat") as cat:
        kept = cat.put_blob(b"\xff\xfe\x00 said\n" + b'{"total_cost_usd": 0.25}\n')
        trial = EvalTrial("t1", "r", "a", "x", 0, "done", agent_log_ref=kept)

        assert trial_costs(cat, [trial]) == {"t1": 0.25}


def test_a_log_that_cannot_be_read_is_no_cost(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "cat") as cat:
        gone = EvalTrial("t1", "r", "a", "x", 0, "done", agent_log_ref="sha256:" + "0" * 64)

        assert trial_costs(cat, [gone]) == {"t1": None}


_json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=4),
    lambda parts: (
        st.lists(parts, max_size=2) | st.dictionaries(st.text(max_size=4), parts, max_size=2)
    ),
    max_leaves=6,
)
# an int of any size: json reads one no float holds, and the reader must not raise on it
_amounts = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=False, width=64),
    st.text(max_size=12),
    _json_values,
)
_noise = st.sampled_from(["", "{", "not json", '{"type":"assistant"}', "[1,2]", "x" * 300])


@settings(max_examples=400)
@given(
    amount=_amounts,
    before=st.lists(st.tuples(_noise, st.booleans()), max_size=4),
    tail=st.text(max_size=40),
)
def test_any_log_at_all_is_read_for_a_cost_or_for_none_and_never_raises(
    amount: Any, before: list[tuple[str, bool]], tail: str
) -> None:
    """The log is what a harness wrote: malformed, huge and oddly encoded input is all possible.
    A law apart from the code: the cost is the ``total_cost_usd`` of the last line that is a
    JSON object holding one that is a finite number of 0 or more, and not a bool; and where no
    line is, it is None. Kills the mutants of ``cost_in_log`` that take the first line's cost
    for the last's, that read another key, that take text or a bool for an amount, and that
    raise on a line that is no JSON."""
    fits = False
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        try:
            fits = math.isfinite(amount)
        except OverflowError:  # an int no float holds
            fits = False
    usable = fits
    last = {"type": "result", "total_cost_usd": amount}
    lines = [noise if as_noise else json.dumps(_result(0.5)) for noise, as_noise in before]
    text = "\n".join([*lines, json.dumps(last), tail])

    found = cost_in_log(text)

    assert found == (float(amount) if usable and amount >= 0 else None)
    if found is not None:
        assert math.copysign(1.0, found) == 1.0  # a negative zero is read as zero


# --- a run to report on ------------------------------------------------------------------


def _cost_run(root: Path) -> FileCatalog:
    """Three arms. ``measured``: three trials that each reported a cost, two of them passing.
    ``mixed``: three trials, one of which reported none. ``no_pass``: two trials with costs and
    neither passing. ``unmeasured``: two trials and no harness said a cost."""
    profile: dict[str, list[tuple[Outcome, float | None]]] = {
        "measured": [(Outcome.PASSED, 0.1), (Outcome.FAILED_TESTS, 0.2), (Outcome.PASSED, 0.3)],
        "mixed": [(Outcome.PASSED, 0.3), (Outcome.FAILED_TESTS, None), (Outcome.PASSED, 0.6)],
        "no_pass": [(Outcome.FAILED_TESTS, 0.25), (Outcome.TIMEOUT, 0.75)],
        "unmeasured": [(Outcome.PASSED, None), (Outcome.FAILED_TESTS, None)],
    }
    cat = FileCatalog(root / "cat")
    store = EvalStore(cat)
    store.create_run(
        run_id=RUN,
        config_hash=_HASH,
        config_blob=cat.put_blob(b"{}"),
        task_set_hash=_HASH,
        prompt_hash=_HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for arm_id, trials in profile.items():
        store.add_arm(EvalArm(RUN, arm_id, _HASH, "claude", "2.1.3", None, None, "m", "{}"))
        planned = store.plan_trials(RUN, [(arm_id, f"t{i}", 0) for i in range(len(trials))])
        for trial, (outcome, cost) in zip(planned, trials, strict=True):
            log = _stream(_result(None if cost is None else cost))
            store.finish_trial(
                trial.trial_id, outcome, agent_wall_seconds=5.0, agent_log_ref=cat.put_blob(log)
            )
    store.set_run_status(RUN, "finished")
    return cat


def _report(root: Path) -> tuple[Any, str, str]:
    with _cost_run(root) as cat:
        report = build_report(EvalStore(cat), RUN, catalog=cat)
    return report, render_text(report), render_json(report)


def test_an_arm_s_cost_is_the_sum_the_means_and_how_many_trials_reported_one(
    tmp_path: Path,
) -> None:
    report, _, _ = _report(tmp_path)
    arms = {arm.arm_id: arm for arm in report.arms}

    measured = arms["measured"]
    assert (measured.cost, measured.measured_cost_trials) == ("measured", 3)
    assert measured.total_cost_usd == pytest.approx(0.6)
    assert measured.mean_cost_usd == pytest.approx(0.2)
    assert measured.mean_cost_usd_passing == pytest.approx(0.2)


def test_a_trial_that_reported_no_cost_is_left_out_of_the_sum_and_the_mean_and_counted(
    tmp_path: Path,
) -> None:
    report, _, _ = _report(tmp_path)
    mixed = {arm.arm_id: arm for arm in report.arms}["mixed"]

    assert (mixed.cost, mixed.measured_cost_trials) == ("partial", 2)
    assert mixed.total_cost_usd == pytest.approx(0.9)  # 0.3 + 0.6, and never a 0 for the third
    assert mixed.mean_cost_usd == pytest.approx(0.45)
    assert mixed.mean_cost_usd_passing == pytest.approx(0.45)


def test_an_arm_with_no_passing_trial_has_no_cost_per_pass_and_never_a_division_by_zero(
    tmp_path: Path,
) -> None:
    report, text, shown_json = _report(tmp_path)
    no_pass = {arm.arm_id: arm for arm in report.arms}["no_pass"]

    assert (no_pass.total_cost_usd, no_pass.mean_cost_usd_passing) == (1.0, None)
    assert "per passing trial NA" in text
    shown = {arm["arm_id"]: arm for arm in json.loads(shown_json)["arms"]}
    assert shown["no_pass"]["mean_cost_usd_passing"] is None


def test_an_arm_no_harness_said_a_cost_for_is_unmeasured_and_holds_nulls(tmp_path: Path) -> None:
    report, text, shown_json = _report(tmp_path)
    unmeasured = {arm.arm_id: arm for arm in report.arms}["unmeasured"]
    shown = {arm["arm_id"]: arm for arm in json.loads(shown_json)["arms"]}["unmeasured"]

    assert (unmeasured.cost, unmeasured.total_cost_usd, unmeasured.mean_cost_usd) == (
        "unmeasured",
        None,
        None,
    )
    assert shown["cost"] == "unmeasured"
    for key in ("total_cost_usd", "mean_cost_usd", "mean_cost_usd_passing"):
        assert shown[key] is None, key
    assert "cost: unmeasured" in text


def test_the_report_json_holds_the_cost_fields_and_the_text_the_same_figures(
    tmp_path: Path,
) -> None:
    _, text, shown_json = _report(tmp_path)
    shown = json.loads(shown_json)["arms"]
    assert [arm.get("cost") for arm in shown] == ["measured", "partial", "measured", "unmeasured"]
    assert [arm.get("measured_cost_trials") for arm in shown] == [3, 2, 2, 0]
    assert shown[0].get("total_cost_usd") == pytest.approx(0.6)
    assert shown[1].get("total_cost_usd") == pytest.approx(0.9)

    for line in (
        "  cost: 0.6000 USD total  per trial 0.2000  per passing trial 0.2000"
        "  (harness-reported list price, not a bill)",
        "  cost: partial  0.9000 USD measured over 2 of 3 trials  per trial 0.4500"
        "  per passing trial 0.4500  (harness-reported list price, not a bill)",
        "  cost: 1.0000 USD total  per trial 0.5000  per passing trial NA"
        "  (harness-reported list price, not a bill)",
        "  cost: unmeasured",
    ):
        assert line in text, line


def test_the_report_prices_nothing_of_its_own(tmp_path: Path) -> None:
    # The report's rule, as it stood: Assay computes no price. What is new is the one figure
    # the harness reported, and it is named as that wherever it stands: on every line of the
    # text that says "cost" or "USD", and in the JSON under the five keys that hold it. No
    # other money word is anywhere, and "price" stands in no other phrase than "list price".
    _, text, shown_json = _report(tmp_path)

    assert_prices_nothing_of_its_own(text, shown_json)


# --- the run's page ----------------------------------------------------------------


def _cost_app(root: Path, monkeypatch: pytest.MonkeyPatch) -> WebApp:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    eval_config = load_eval_config(write_eval_config(root))
    with FileCatalog(root / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, RUN, (ARM_A, ARM_B, NO_PASS), status="finished")
        # arm-a: two trials with a cost, one passing; arm-b: one with, one without
        make_trial(
            store,
            RUN,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(_stream(_result(0.4213))),
        )
        make_trial(
            store,
            RUN,
            ARM_A,
            OTHER,
            Outcome.FAILED_TESTS,
            agent_log_ref=catalog.put_blob(_stream(_result(0.0787))),
        )
        make_trial(
            store,
            RUN,
            ARM_B,
            TASK_ID,
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(_stream(_result(1.25))),
        )
        make_trial(
            store,
            RUN,
            ARM_B,
            OTHER,
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(b"no harness said a cost\n"),
        )
        # no-pass: two trials with a cost, and neither passing
        make_trial(
            store,
            RUN,
            NO_PASS,
            TASK_ID,
            Outcome.FAILED_TESTS,
            agent_log_ref=catalog.put_blob(_stream(_result(0.25))),
        )
        make_trial(
            store,
            RUN,
            NO_PASS,
            OTHER,
            Outcome.TIMEOUT,
            agent_log_ref=catalog.put_blob(_stream(_result(0.75))),
        )
    return review_app(root, eval_config)


def test_the_run_page_shows_each_trial_s_cost_and_leaves_one_that_has_none_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with served(_cost_app(tmp_path, monkeypatch)) as running:
        page = running.get(f"/eval/run/{RUN}")

    body = flat(page.text)
    # the cost cell is the one before the flags cell #272 added at the row's end
    rows = {(row[0], row[1]): row[-2] for row in _cells(page.text, "<h2>Trials</h2>")}
    assert rows == {
        (ARM_A, TASK_ID): "0.4213 USD",
        (ARM_A, OTHER): "0.0787 USD",
        (ARM_B, TASK_ID): "1.2500 USD",
        (ARM_B, OTHER): "not measured",
        (NO_PASS, TASK_ID): "0.2500 USD",
        (NO_PASS, OTHER): "0.7500 USD",
    }
    assert "<th>Statement</th><th>Cost</th><th>Flags</th></tr></thead>" in body


def test_the_arms_table_shows_the_sum_the_means_and_how_many_trials_had_a_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with served(_cost_app(tmp_path, monkeypatch)) as running:
        page = running.get(f"/eval/run/{RUN}")

    rows = {cells[0]: cells for cells in _cells(page.text, "<h2>Arms</h2>")}
    assert rows[ARM_A][-1] == (
        "0.5000 USD total, 0.2500 per trial, 0.4213 per passing trial; 2 of 2 trials had a cost"
    )
    assert rows[ARM_B][-1] == (
        "1.2500 USD total, 1.2500 per trial, 1.2500 per passing trial; 1 of 2 trials had a cost"
    )


def test_the_page_says_the_cost_is_the_harness_s_list_price_and_not_a_bill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with served(_cost_app(tmp_path, monkeypatch)) as running:
        page = running.get(f"/eval/run/{RUN}")

    assert shown(
        "Cost is what the harness reported for each trial at the model's list price: the "
        "harness's own estimate, and not a bill."
    ) in flat(page.text)


def test_a_run_whose_harnesses_said_no_cost_shows_na_and_none_and_never_a_zero(
    site: Site,
) -> None:
    page = site.get("/eval/run/night-2026-12-09")
    body = flat(page.text)

    rows = {cells[0]: cells for cells in _cells(page.text, "<h2>Arms</h2>")}
    assert rows[ARM_A][-1] == "not measured" and rows[ARM_B][-1] == "not measured"
    trials = _cells(page.text, "<h2>Trials</h2>")
    assert {row[-2] for row in trials} == {"not measured"}
    assert "<th>Statement</th><th>Cost</th><th>Flags</th></tr></thead>" in body


def test_an_arm_whose_trials_with_a_cost_none_passed_says_no_cost_per_passing_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with served(_cost_app(tmp_path, monkeypatch)) as running:
        page = running.get(f"/eval/run/{RUN}")

    rows = {cells[0]: cells for cells in _cells(page.text, "<h2>Arms</h2>")}
    assert rows[NO_PASS][-1] == (
        "1.0000 USD total, 0.5000 per trial, not measured per passing trial; "
        "2 of 2 trials had a cost"
    )


def test_the_run_page_says_not_measured_where_no_cost_was_reported_and_a_zero_where_zero_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trial whose harness reported no cost, and an arm none of whose trials did, have ``not
    measured`` in their cost cells — never ``n/a`` and never a zero. A harness that reported a
    cost of zero is shown a zero, in its trial's row and in its arm's sum."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, "zeroed", (ARM_A, ARM_B), status="finished")
        make_trial(
            store,
            "zeroed",
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(_stream(_result(0.0))),
        )
        make_trial(
            store,
            "zeroed",
            ARM_A,
            OTHER,
            Outcome.FAILED_TESTS,
            agent_log_ref=catalog.put_blob(b"no harness said a cost\n"),
        )
        make_trial(store, "zeroed", ARM_B, TASK_ID, Outcome.PASSED)
    with served(review_app(tmp_path, eval_config)) as running:
        page = running.get("/eval/run/zeroed")

    assert page.status == 200
    rows = {cells[0]: cells for cells in _cells(page.text, "<h2>Arms</h2>")}
    assert rows[ARM_A][-1] == (
        "0.0000 USD total, 0.0000 per trial, 0.0000 per passing trial; 1 of 2 trials had a cost"
    )
    assert rows[ARM_B][-1] == "not measured"
    trials = {(row[0], row[1]): row[-2] for row in _cells(page.text, "<h2>Trials</h2>")}
    assert trials == {
        (ARM_A, TASK_ID): "0.0000 USD",
        (ARM_A, OTHER): "not measured",
        (ARM_B, TASK_ID): "not measured",
    }
    assert "n/a" not in page.text


def test_the_run_page_reads_each_trial_s_log_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Once for its row in the trials table, and the report's sums are taken from that reading:
    # a second would double what the page spends on logs.
    app = _cost_app(tmp_path, monkeypatch)
    with FileCatalog(tmp_path / CATALOG) as catalog:
        logs = [one.agent_log_ref for one in EvalStore(catalog).trials(RUN) if one.agent_log_ref]
    reads: list[str] = []
    get_blob = FileCatalog.get_blob

    def counting(self: FileCatalog, ref: str) -> bytes:
        reads.append(ref)
        return get_blob(self, ref)

    monkeypatch.setattr(FileCatalog, "get_blob", counting)
    with served(app) as running:
        page = running.get(f"/eval/run/{RUN}")

    assert page.status == 200
    assert len(logs) == 6
    assert Counter(ref for ref in reads if ref in logs) == Counter(logs)
