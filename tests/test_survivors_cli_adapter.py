"""What a command word of the generic `cli` adapter renders, and what its report makes of an
exit and of output that says nothing readable: the survivors the mutation gate named in
`src/assay/eval/adapters/cli_adapter.py`, one test each behaviour. Every test drives the
adapter as a run does: a harness spec in, an invocation or a report out."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_eval_adapters import _cli_spec, _ctx

from assay.config.errors import ConfigError
from assay.eval.adapters import CliAdapter
from assay.eval.adapters.base import AgentProcessResult, Usage


def _result(**overrides: object) -> AgentProcessResult:
    defaults: dict[str, object] = {
        "exit_code": 0,
        "timed_out": False,
        "stdout": "",
        "stderr": "",
        "wall_seconds": 0.1,
    }
    defaults.update(overrides)
    return AgentProcessResult(**defaults)  # type: ignore[arg-type]


# Kills assay.eval.adapters.cli_adapter.x__render_template__mutmut_5: a word may hold an
# escaped brace before a placeholder, and the literal text after it is still rendered.
def test_a_word_holding_an_escaped_brace_and_a_placeholder_renders_both() -> None:
    adapter = CliAdapter(_cli_spec(command=("agent", "{{lit}}-{model}")))

    said = adapter.invocation(_ctx())

    assert said.argv == ("agent", "{lit}-sonnet-4")


# Kills assay.eval.adapters.cli_adapter.x__render_template__mutmut_11.
def test_a_parameter_the_template_names_but_the_arm_does_not_give_is_refused() -> None:
    adapter = CliAdapter(_cli_spec(command=("agent", "{param.effort}")))

    with pytest.raises(ConfigError) as refused:
        adapter.invocation(replace(_ctx(), params={}))

    assert refused.value.problems == ("params.effort: missing parameter referenced by template",)


# Kills assay.eval.adapters.cli_adapter.x__render_template__mutmut_15.
def test_a_placeholder_that_names_nothing_is_refused() -> None:
    adapter = CliAdapter(_cli_spec(command=("agent", "{nope}")))

    with pytest.raises(ConfigError) as refused:
        adapter.invocation(_ctx())

    assert refused.value.problems == ("template: unknown placeholder {nope}",)


# Kills assay.eval.adapters.cli_adapter.xǁCliAdapterǁreport__mutmut_7, _10 and _13: an exit
# that says the harness failed, and was no timeout, is a crash even where no usage is asked.
def test_an_exit_that_says_the_harness_failed_and_was_no_timeout_is_a_crash() -> None:
    adapter = CliAdapter(_cli_spec(usage="none"))

    rep = adapter.report(_ctx(), _result(exit_code=1, stdout="noise"))

    assert rep.crashed is True


# Kills assay.eval.adapters.cli_adapter.xǁCliAdapterǁreport__mutmut_10: a process whose exit
# was never read is not held to have failed.
def test_a_process_that_left_no_exit_code_is_not_a_crash() -> None:
    adapter = CliAdapter(_cli_spec(usage="none"))

    rep = adapter.report(_ctx(), _result(exit_code=None, stdout="noise"))

    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.xǁCliAdapterǁreport__mutmut_13: a timeout is a
# timeout, not a crash, whatever it left as its exit.
def test_a_timeout_is_not_a_crash_even_where_it_left_an_exit_code() -> None:
    adapter = CliAdapter(_cli_spec(usage="none"))

    rep = adapter.report(_ctx(), _result(exit_code=1, timed_out=True, stdout="noise"))

    assert rep.crashed is False


# What assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_2, _3 and _4 turn, and what
# xǁCliAdapterǁreport__mutmut_18 and _19 turn, is read only here: a harness that asks no
# usage is never crashed for its output, whatever the output says.
def test_a_harness_that_asks_no_usage_is_never_crashed_for_its_output() -> None:
    adapter = CliAdapter(_cli_spec(usage="none"))

    rep = adapter.report(_ctx(), _result(exit_code=0, stdout="not json"))

    assert rep.usage is None
    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_14 and _16: output that
# names no `usage` object is read as the usage object itself.
def test_usage_is_read_off_the_top_level_where_no_usage_object_is_named() -> None:
    adapter = CliAdapter(_cli_spec(usage="anthropic_json"))

    rep = adapter.report(_ctx(), _result(stdout='{"input_tokens": 7, "output_tokens": 9}'))

    assert rep.usage == Usage(input_tokens=7, output_tokens=9)
    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_11 (a JSON list),
# _20 (`usage` not an object), _55 and _60 (a count that is no int, or missing),
# _56 and _57 (a boolean where an int is expected), _61 and _66 (a negative count).
@pytest.mark.parametrize(
    ("stdout",),
    [
        pytest.param("[1, 2]", id="a-json-list"),
        pytest.param('{"usage": 5}', id="usage-not-an-object"),
        pytest.param('{"usage": {"output_tokens": 3}}', id="a-missing-count"),
        pytest.param('{"usage": {"input_tokens": "many", "output_tokens": 3}}', id="a-word"),
        pytest.param('{"usage": {"input_tokens": true, "output_tokens": 3}}', id="a-true-input"),
        pytest.param('{"usage": {"input_tokens": 3, "output_tokens": true}}', id="a-true-output"),
        pytest.param('{"usage": {"input_tokens": -1, "output_tokens": 5}}', id="a-negative-count"),
    ],
)
def test_output_that_says_nothing_readable_is_a_crash_where_usage_was_promised(
    stdout: str,
) -> None:
    adapter = CliAdapter(_cli_spec(usage="anthropic_json"))

    rep = adapter.report(_ctx(), _result(exit_code=0, stdout=stdout))

    assert rep.crashed is True
    assert rep.usage is None


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_62, _63, _64 and _65: a
# count of none is a count, and no crash.
def test_zero_counts_are_usage_and_not_a_crash() -> None:
    adapter = CliAdapter(_cli_spec(usage="anthropic_json"))

    rep = adapter.report(
        _ctx(), _result(stdout='{"usage": {"input_tokens": 0, "output_tokens": 0}}')
    )

    assert rep.usage == Usage(input_tokens=0, output_tokens=0)
    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_31, _32, _33, _34, _35,
# _37, _39, _40, _44, _45, _47, _49 and _50: the mode is read, and so are its own names.
def test_openai_usage_is_read_under_its_own_names() -> None:
    adapter = CliAdapter(_cli_spec(usage="openai_json"))

    rep = adapter.report(
        _ctx(), _result(stdout='{"usage": {"prompt_tokens": 10, "completion_tokens": 4}}')
    )

    assert rep.usage == Usage(input_tokens=10, output_tokens=4)
    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_36, _38, _41, _42, _43,
# _46, _48, _51, _52 and _53: the other spelling is read where the mode's own is missing.
def test_openai_usage_falls_back_to_the_other_spelling() -> None:
    adapter = CliAdapter(_cli_spec(usage="openai_json"))

    rep = adapter.report(
        _ctx(), _result(stdout='{"usage": {"input_tokens": 8, "output_tokens": 2}}')
    )

    assert rep.usage == Usage(input_tokens=8, output_tokens=2)
    assert rep.crashed is False


# Kills assay.eval.adapters.cli_adapter.x__extract_usage__mutmut_54: a mode the config never
# gives but a hand-built spec may carry is a crash, not a silently read trial.
def test_a_usage_mode_the_adapter_cannot_read_is_a_crash_whatever_the_output_says() -> None:
    adapter = CliAdapter(_cli_spec(usage="bogus"))

    rep = adapter.report(
        _ctx(), _result(stdout='{"usage": {"input_tokens": 1, "output_tokens": 1}}')
    )

    assert rep.crashed is True
    assert rep.usage is None
