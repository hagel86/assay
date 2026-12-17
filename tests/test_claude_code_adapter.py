"""The Claude Code adapter: what it makes a harness run, and the transcript and the token count
it reads from what Claude Code printed.

The recorded streams under ``tests/fixtures/harness/`` are written from Claude Code's documented
stream-json shapes; none was recorded from a run. Every test here reads text: no token is spent,
no container is started and no network is touched.
"""

from __future__ import annotations

import io
import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from test_edit_statement import TASK_ID
from test_eval_adapters import _cli_spec, _ctx
from test_eval_replay import _run, _says
from test_web_app import TOKEN, TOKEN_ENV, build, served, shown
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    make_run,
    make_trial,
    review_app,
    trial_path,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.eval.adapters import (
    ClaudeCodeAdapter,
    CliAdapter,
    Usage,
    adapter_for,
    check_adapter_contract,
)
from assay.eval.adapters.base import AgentProcessResult, ReplayEvent
from assay.eval.adapters.registry import _REGISTRY
from assay.eval.config import load_eval_config
from assay.eval.replay import store_transcript
from assay.eval.run import run_replay
from assay.eval.store import EvalStore
from assay.eval.types import HarnessSpec, ReplaySpec
from assay.testing.fake_sandbox import FakeBackend
from assay.types import Outcome

_FIXTURES = Path(__file__).parent / "fixtures" / "harness"
_CLAUDE = _FIXTURES / "claude_code"
_COMMAND = ("/opt/harness/bin/claude", "-p", "--model", "{model}")
# The spans of the recorded stream: a tool call's id as Claude Code gives one.
READ = "toolu_01READ" + "0" * 22
BASH = "toolu_01BASH" + "0" * 22
EDIT = "toolu_01EDIT" + "0" * 22


def _spec(command: tuple[str, ...] = _COMMAND, usage: str = "anthropic_json") -> HarnessSpec:
    return HarnessSpec(name="claude_code", adapter="claude_code", command=command, usage=usage)


def _printed(stdout: str, *, exit_code: int | None = 0) -> AgentProcessResult:
    return AgentProcessResult(
        exit_code=exit_code, timed_out=False, stdout=stdout, stderr="", wall_seconds=0.1
    )


def _stream(*lines: dict[str, Any] | str) -> str:
    """A stream-json log: a JSON object to a line, or a line as it is."""
    return "".join(
        (line if isinstance(line, str) else json.dumps(line)).rstrip("\n") + "\n" for line in lines
    )


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool_use(id: str, name: str, input: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": id, "name": name, "input": input}


def _assistant(
    *blocks: dict[str, Any], parent: str | None = None, agent: str | None = None
) -> dict[str, Any]:
    said: dict[str, Any] = {
        "type": "assistant",
        "uuid": "a-" + "-".join(str(number) for number in range(4)),
        "session_id": "s",
        "message": {"id": "msg_1", "role": "assistant", "model": "m", "content": list(blocks)},
        "parent_tool_use_id": parent,
    }
    if agent is not None:
        said["agent_id"] = agent
    return said


def _tool_result(id: str, content: Any, is_error: bool = False) -> dict[str, Any]:
    """The user line that carries one tool's result."""
    return {
        "type": "user",
        "parent_tool_use_id": None,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": id, "content": content, "is_error": is_error}
            ],
        },
    }


def _init() -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "model": "m", "tools": ["Bash", "Read"]}


def _result(**more: Any) -> dict[str, Any]:
    said: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "duration_ms": 20,
        "total_cost_usd": 0.0,
        "result": "done",
        "usage": {"input_tokens": 7, "output_tokens": 3},
        "permission_denials": [],
    }
    said.update(more)
    return said


def _said(stdout: str, spec: HarnessSpec | None = None) -> list[tuple[str, str]]:
    """What the adapter makes of ``stdout``: the kind and the text of each event."""
    report = ClaudeCodeAdapter(spec or _spec()).report(_ctx(), _printed(stdout))
    return [(event.kind, event.text) for event in report.events]


# How a line of result is said: the line above, and what the agent answered below it.
_ENDING = (
    "success; 1 turn; 20 ms; cost 0.0000 USD, as the harness reports it at the list price; "
    "tokens 7 in (7 input, 0 written to the cache, 0 read from it), 3 out\n"
    "done"
)
_KEPT = 2_000  # the characters of one tool's input or output that a transcript keeps


# --- what it makes the harness run ----------------------------------------------------------------


def test_the_command_runs_claude_code_with_its_stream_and_its_transcript() -> None:
    argv = ClaudeCodeAdapter(_spec()).invocation(_ctx()).argv

    assert argv == (
        "/opt/harness/bin/claude",
        "-p",
        "--model",
        "sonnet-4",
        "--output-format",
        "stream-json",
        "--verbose",
    )


def test_the_rest_of_the_invocation_is_the_cli_adapter_s() -> None:
    spec = _cli_spec(adapter="claude_code")
    cli = CliAdapter(replace(spec, adapter="cli")).invocation(_ctx())

    said = ClaudeCodeAdapter(spec).invocation(_ctx())

    assert said == replace(cli, argv=cli.argv + ("--output-format", "stream-json", "--verbose"))


@pytest.mark.parametrize(
    "carried",
    [
        ("--output-format", "stream-json", "--verbose"),
        ("--verbose", "--output-format=stream-json"),
    ],
    ids=["as two words", "as one word"],
)
def test_a_command_that_carries_the_flags_already_is_left_as_it_is(
    carried: tuple[str, ...],
) -> None:
    command = _COMMAND + carried

    argv = ClaudeCodeAdapter(_spec(command)).invocation(_ctx()).argv

    assert argv == ("/opt/harness/bin/claude", "-p", "--model", "sonnet-4") + carried


@pytest.mark.parametrize(
    ("written", "format"),
    [
        (("--output-format", "json"), "json"),
        (("--output-format=text",), "text"),
        (("--output-format", "json", "--verbose"), "json"),
    ],
    ids=["two words", "one word", "with verbose"],
)
def test_a_command_that_names_another_output_format_is_refused(
    written: tuple[str, ...], format: str
) -> None:
    # Under another format Claude Code prints no stream, so there would be no transcript.
    with pytest.raises(ConfigError) as refused:
        ClaudeCodeAdapter(_spec(_COMMAND + written)).invocation(_ctx())

    (problem,) = refused.value.problems
    assert problem.startswith("harnesses.claude_code.command: ")
    assert problem.endswith(f"the command asks for {format!r}")


def test_a_command_whose_output_format_flag_has_no_value_is_refused_too() -> None:
    with pytest.raises(ConfigError) as refused:
        ClaudeCodeAdapter(_spec(_COMMAND + ("--output-format",))).invocation(_ctx())

    assert refused.value.problems[0].endswith("the command asks for ''")


def test_the_adapter_passes_the_contract_check() -> None:
    check_adapter_contract(ClaudeCodeAdapter(_spec()), _ctx())


def test_a_harness_configured_for_claude_code_gets_the_adapter_and_cli_is_still_cli() -> None:
    assert isinstance(adapter_for(_spec()), ClaudeCodeAdapter)
    assert type(adapter_for(_cli_spec())) is CliAdapter


# --- a recorded stream, converted -----------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(_REGISTRY))
def test_a_recorded_stream_converts_into_the_expected_events_and_usage(kind: str) -> None:
    # For every registered adapter: its recorded native stream, under
    # tests/fixtures/harness/<adapter>/stream.*, converts into the events of the
    # expected_events.json beside it, field by field; the usage and the verdict on a crash
    # are the file's.
    directory = _FIXTURES / kind
    (recorded,) = directory.glob("stream.*")
    stream = recorded.read_text(encoding="utf-8")
    expected = json.loads((directory / "expected_events.json").read_text(encoding="utf-8"))
    spec = HarnessSpec(name=kind, adapter=kind, command=_COMMAND, usage="anthropic_json")

    report = adapter_for(spec).report(_ctx(), _printed(stream))

    assert report.events == tuple(ReplayEvent(**one) for one in expected["events"])
    assert report.usage == (Usage(**expected["usage"]) if expected["usage"] else None)
    assert report.crashed is expected["crashed"]


def test_a_tool_result_is_tied_to_its_call_by_the_span_it_names_not_by_its_place() -> None:
    # Two calls go out together and their results come back in the other order.
    stream = _stream(
        _assistant(_tool_use("toolu_a", "Bash", {"command": "make"})),
        _assistant(_tool_use("toolu_b", "Edit", {"file_path": "/work/a.py"})),
        _tool_result("toolu_b", "updated"),
        _tool_result("toolu_a", "built"),
        _result(),
    )

    assert _said(stream) == [
        ("tool_call", '[toolu_a] Bash {"command": "make"}'),
        ("tool_call", '[toolu_b] Edit {"file_path": "/work/a.py"}'),
        ("tool_result", "[toolu_b] updated"),
        ("tool_result", "[toolu_a] built"),
        ("run_ended", _ENDING),
    ]


def test_one_assistant_message_with_text_and_a_call_is_a_message_then_the_call() -> None:
    stream = _stream(
        _init(),
        _assistant(_text("Looking now."), _tool_use("toolu_a", "Read", {"file_path": "/f"})),
        _tool_result("toolu_a", "contents"),
        _result(),
    )

    assert _said(stream) == [
        ("run_started", "model m; tools: Bash, Read"),
        ("assistant_message", "Looking now."),
        ("tool_call", '[toolu_a] Read {"file_path": "/f"}'),
        ("tool_result", "[toolu_a] contents"),
        ("run_ended", _ENDING),
    ]


def test_a_tool_output_s_trailing_newlines_are_not_kept() -> None:
    # The end of a tool's output is not padded with the newlines it ended in.
    stream = _stream(_tool_result("toolu_a", "first\nsecond\n\n"), _result())

    assert _said(stream)[0] == ("tool_result", "[toolu_a] first\nsecond")


# --- the edge cases -------------------------------------------------------------------------------


def test_a_tool_call_whose_result_never_came_is_a_call_alone() -> None:
    stream = _stream(_assistant(_tool_use("toolu_a", "Bash", {"command": "sleep 9"})), _result())

    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(stream))

    assert _said(stream) == [
        ("tool_call", '[toolu_a] Bash {"command": "sleep 9"}'),
        ("run_ended", _ENDING),
    ]
    assert report.crashed is False


def test_a_tool_result_whose_call_was_never_seen_names_its_span_all_the_same() -> None:
    stream = _stream(_tool_result("toolu_unseen", "orphan"), _result())

    assert _said(stream)[:1] == [("tool_result", "[toolu_unseen] orphan")]


def test_a_stream_with_no_line_of_result_keeps_its_events_and_has_no_count() -> None:
    # The agent was cut off: what it said and did is the transcript, and nothing says what it
    # spent. A harness expected to report a count and reporting none has crashed.
    stream = _stream(_assistant(_text("Half way.")), _tool_result("toolu_a", "x"))

    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(stream))

    assert [kind for kind, _ in _said(stream)] == ["assistant_message", "tool_result"]
    assert (report.usage, report.crashed) == (None, True)
    uncaring = ClaudeCodeAdapter(_spec(usage="none")).report(_ctx(), _printed(stream))
    assert (uncaring.usage, uncaring.crashed) == (None, False)


def test_a_malformed_line_is_kept_as_it_is_and_the_rest_is_converted() -> None:
    stream = _stream(
        _assistant(_text("Before.")),
        "warning: could not read the settings file\n",
        _result(),
    )

    assert _said(stream) == [
        ("assistant_message", "Before."),
        ("unparsed", "warning: could not read the settings file"),
        ("run_ended", _ENDING),
    ]


@pytest.mark.parametrize("line", ["[1, 2]", '"a string"', "null", "{}, {}"], ids=str)
def test_a_line_that_is_json_but_no_object_is_kept_as_it_is(line: str) -> None:
    assert _said(_stream(line, _result())) == [("unparsed", line), ("run_ended", _ENDING)]


def test_a_line_nested_deeper_than_a_json_reader_reads_is_kept_as_it_is() -> None:
    # A model may write a structure of any depth and a tool may echo it. The reader recurses
    # only so far: the line it cannot read is kept like any other, and the rest is converted.
    deep = '{"type": "assistant", "message": ' + "[" * 10_000 + "]" * 10_000 + "}"

    said = _said(_stream(_assistant(_text("Before.")), deep, _result()))

    assert [kind for kind, _ in said] == ["assistant_message", "unparsed", "run_ended"]
    assert said[1] == (
        "unparsed",
        deep[:_KEPT] + "\n[line truncated: 18,034 more characters not kept]",
    )


def test_half_a_surrogate_pair_is_kept_as_what_stands_for_what_cannot_be_read() -> None:
    # JSON may write one half of a surrogate pair, which is no character in a text. Kept as
    # written it would be stored, and then fail every printing of the transcript. The
    # characters on either side of that range are characters, and are kept as they are.
    stream = _stream(
        '{"type": "assistant", "message": {"content":'
        ' [{"type": "text", "text": "a \\ud800 half \\ud7ff \\ue000"}]}}',
        '{"type": "user", "message": {"content":'
        ' [{"type": "tool_result", "tool_use_id": "toolu_a", "content": "b \\udfff half"}]}}',
        _result(),
    )
    assert "\\ud800" in stream  # the escape as JSON writes it, not a character

    said = _said(stream)

    assert said[:2] == [
        ("assistant_message", "a \ufffd half \ud7ff \ue000"),
        ("tool_result", "[toolu_a] b \ufffd half"),
    ]
    for _, text in said:
        text.encode("utf-8")


def test_a_tool_output_keeps_its_trailing_spaces_and_loses_only_its_newlines() -> None:
    assert _said(_stream(_tool_result("toolu_a", "done  \t\n\n"), _result())) == [
        ("tool_result", "[toolu_a] done  \t"),
        ("run_ended", _ENDING),
    ]


def test_an_empty_line_is_nothing() -> None:
    assert _said("\n\n  \n") == []


def test_nothing_printed_is_no_event_no_count_and_a_crash() -> None:
    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(""))

    assert report.events == () and report.usage is None and report.crashed is True


def test_a_line_of_a_kind_the_adapter_does_not_know_is_passed_over() -> None:
    # Partial-message events are streamed only on request, and carry nothing of the transcript.
    stream = _stream(
        {"type": "stream_event", "uuid": "e1", "event": {"type": "content_block_delta"}},
        _result(),
    )

    assert _said(stream) == [("run_ended", _ENDING)]


def test_a_tool_result_in_error_says_so() -> None:
    stream = _stream(_tool_result("toolu_a", "No such file.", is_error=True), _result())

    assert _said(stream)[0] == ("tool_result", "[toolu_a] error: No such file.")


def test_a_result_in_error_says_what_went_wrong() -> None:
    stream = _result(
        subtype="error_during_execution", is_error=True, result="Command failed with exit 1"
    )

    (event,) = _said(_stream(stream))

    assert event[0] == "run_ended"
    assert event[1].endswith("\nerror: Command failed with exit 1")


def test_a_line_of_result_that_says_no_cost_no_count_and_no_answer_says_so() -> None:
    stream = _result(total_cost_usd=None, usage=None, result=None)

    assert _said(_stream(stream)) == [
        ("run_ended", "success; 1 turn; 20 ms; no cost reported; tokens none reported")
    ]


@pytest.mark.parametrize(
    "line",
    [
        {"type": "assistant"},
        {"type": "assistant", "message": "a text, not blocks"},
        {"type": "user"},
        {"type": "user", "message": "the prompt, echoed"},
        {"type": "user", "message": {"content": ["not a block", 3]}},
    ],
    ids=["no message", "text for blocks", "user with no message", "echoed prompt", "no block"],
)
def test_a_message_that_carries_nothing_the_adapter_reads_is_no_event(line: dict[str, Any]) -> None:
    assert _said(_stream(line, _result())) == [("run_ended", _ENDING)]


def test_a_denied_tool_call_is_an_event_of_its_own() -> None:
    stream = _result(
        permission_denials=[
            {
                "tool_name": "Bash",
                "tool_use_id": "toolu_denied",
                "tool_input": {"command": "rm -rf /"},
            }
        ]
    )

    assert _said(_stream(stream)) == [
        ("permission_denied", '[toolu_denied] Bash {"command": "rm -rf /"}'),
        ("run_ended", _ENDING),
    ]


def test_what_a_subagent_said_names_the_subagent_and_the_call_that_started_it() -> None:
    stream = _stream(
        _assistant(_text("In the subagent."), parent="toolu_parent", agent="a1"),
        _result(),
    )

    assert _said(stream)[0] == (
        "assistant_message",
        "subagent a1, started by the call toolu_parent: In the subagent.",
    )


@pytest.mark.parametrize("usage", ["none", "anthropic_json", "openai_json"])
def test_the_count_is_the_line_of_result_s_whatever_the_usage_mode_says(usage: str) -> None:
    # `usage` is read for one thing by this adapter: whether a stream that reports no count
    # is a crash. The count is the line of result's own.
    report = ClaudeCodeAdapter(_spec(usage=usage)).report(_ctx(), _printed(_stream(_result())))

    assert (report.usage, report.crashed) == (Usage(input_tokens=7, output_tokens=3), False)


def test_usage_is_input_with_the_cache_taken_in_from_the_last_line_of_result() -> None:
    stream = _stream(
        _result(usage={"input_tokens": 1, "output_tokens": 2}),
        _result(
            usage={
                "input_tokens": 30,
                "cache_creation_input_tokens": 30_371,
                "cache_read_input_tokens": 576_327,
                "output_tokens": 150,
            }
        ),
    )

    usage = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(stream)).usage

    assert usage == Usage(input_tokens=606_728, output_tokens=150)


@pytest.mark.parametrize(
    "counted",
    [
        None,
        [],
        {"input_tokens": True, "output_tokens": 3},
        {"input_tokens": -1, "output_tokens": 3},
        {"input_tokens": "7", "output_tokens": 3},
        {"input_tokens": 7.0, "output_tokens": 3},
        {"input_tokens": 7},
    ],
)
def test_a_result_whose_usage_is_no_count_gives_no_count(counted: Any) -> None:
    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(_stream(_result(usage=counted))))

    assert report.usage is None and report.crashed is True


def test_a_long_tool_output_is_cut_with_a_note_saying_how_much_was_left_out() -> None:
    whole = "[toolu_a] " + "x" * 50_000
    stream = _stream(_tool_result("toolu_a", "x" * 50_000), _result())

    (event, _) = _said(stream)

    assert event == (
        "tool_result",
        whole[:_KEPT] + "\n[tool output truncated: 48,010 more characters not kept]",
    )


def test_a_tool_output_at_the_limit_is_kept_whole() -> None:
    whole = "[toolu_a] " + "x" * (_KEPT - len("[toolu_a] "))
    stream = _stream(_tool_result("toolu_a", "x" * (_KEPT - len("[toolu_a] "))), _result())

    assert _said(stream)[0] == ("tool_result", whole)


def test_a_long_tool_input_is_cut_with_a_note_of_its_own() -> None:
    whole = '[toolu_a] Write {"content": "' + "y" * 50_000 + '"}'
    stream = _stream(
        _assistant(_tool_use("toolu_a", "Write", {"content": "y" * 50_000})), _result()
    )

    (event, _) = _said(stream)

    assert event == (
        "tool_call",
        whole[:_KEPT] + "\n[tool input truncated: 48,031 more characters not kept]",
    )


# --- the json format, and a trial -----------------------------------------------------------------


def test_the_json_format_s_one_object_is_read_as_one_line_of_result() -> None:
    # What `claude --output-format json` prints: the line of result alone, over many lines.
    one = (_FIXTURES / "cli" / "stream.json").read_text(encoding="utf-8")
    expected = json.loads((_CLAUDE / "expected_events.json").read_text(encoding="utf-8"))

    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(one))

    # the one line, so the first event
    assert report.events == (ReplayEvent(1, "run_ended", expected["events"][-1]["text"]),)
    assert report.usage == Usage(input_tokens=606_728, output_tokens=150)
    assert report.crashed is False


def test_anthropic_json_still_reads_the_json_format_s_one_object() -> None:
    # The usage parser of `adapter: cli` with `usage: anthropic_json`, for a config that runs
    # Claude Code with `--output-format json`, as the README's example did.
    one = (_FIXTURES / "cli" / "stream.json").read_text(encoding="utf-8")

    report = CliAdapter(_cli_spec()).report(_ctx(), _printed(one))

    assert report.usage == Usage(input_tokens=30, output_tokens=150)
    assert report.events == () and report.crashed is False


def test_a_trial_run_with_the_adapter_keeps_a_transcript_and_replay_prints_it(
    tmp_path: Path,
) -> None:
    # One arm over two tasks on the scripted sandbox: the agent prints the recorded stream,
    # the first trial passes and the second fails its tests. No gateway counts tokens here, so
    # the count is the adapter's.
    stream = (_CLAUDE / "stream.jsonl").read_text(encoding="utf-8")
    config, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says(stream)),
        adapter=lambda spec: ClaudeCodeAdapter(replace(spec, usage="anthropic_json")),
        replay={"store": "all"},
    )

    with FileCatalog(config.catalog_path()) as catalog:
        (trial,) = [row for row in EvalStore(catalog).trials(run_id, "arm-a") if row.epoch == 0][:1]
    assert (trial.input_tokens, trial.output_tokens) == (606_728, 150)
    printed = io.StringIO()

    assert run_replay(config, run_id, trial.task_id, "arm-a", stream=printed) == 0

    text = printed.getvalue()
    assert f'[3] tool_call: [{READ}] Read {{"file_path": "/work/app/retry.py"}}' in text
    assert f"[8] tool_result: [{BASH}] 3 passed in 0.12s" in text
    assert "[9] run_ended: success; 4 turns" in text
    assert "outcome: passed" in text


def test_the_trial_s_page_shows_the_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    stream = (_CLAUDE / "stream.jsonl").read_text(encoding="utf-8")
    events = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(stream)).events
    run = "streamed-2026-12-10"
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, run, (ARM_A,), status="finished")
        trial = make_trial(store, run, ARM_A, TASK_ID, Outcome.PASSED)
        store_transcript(
            store,
            trial.trial_id,
            outcome=Outcome.PASSED,
            stdout=stream,
            stderr="",
            replay=ReplaySpec(store="all"),
            events=events,
        )
    app = review_app(tmp_path, eval_config)
    with served(app) as running:
        page = running.get(trial_path(run, ARM_A, TASK_ID))

    assert page.status == 200
    assert "<h2>Transcript</h2>" in page.text
    assert shown(f'[3] tool_call: [{READ}] Read {{"file_path": "/work/app/retry.py"}}') in page.text
    assert "[9] run_ended: success; 4 turns" in page.text


# --- the verdict on a crash -----------------------------------------------------------------------


def test_a_failed_exit_is_a_crash_whatever_the_stream_said() -> None:
    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(_stream(_result()), exit_code=1))

    assert report.crashed is True


def test_an_exit_code_the_sandbox_did_not_report_is_no_failed_exit() -> None:
    report = ClaudeCodeAdapter(_spec()).report(_ctx(), _printed(_stream(_result()), exit_code=None))

    assert report.crashed is False


def test_an_exit_code_a_timeout_explains_is_no_failed_exit() -> None:
    killed = replace(_printed(_stream(_result()), exit_code=137), timed_out=True)

    report = ClaudeCodeAdapter(_spec()).report(_ctx(), killed)

    assert report.crashed is False


# --- lines in shapes the recorded stream does not hold --------------------------------------------


def test_an_empty_line_between_two_others_breaks_nothing() -> None:
    assert _said(_stream(_assistant(_text("Before.")), "\n", _result())) == [
        ("assistant_message", "Before."),
        ("run_ended", _ENDING),
    ]


def test_an_init_line_with_no_tools_says_so() -> None:
    init = {"type": "system", "subtype": "init", "model": "m"}

    assert _said(_stream(init, _result()))[0] == ("run_started", "model m; tools: none named")


@pytest.mark.parametrize(
    "line",
    [{"type": "system", "subtype": "status"}, {"type": "other", "subtype": "init"}],
    ids=["a system line that is no init", "an init that is no system line"],
)
def test_only_the_system_s_init_line_starts_the_run(line: dict[str, Any]) -> None:
    assert _said(_stream(line, _result())) == [("run_ended", _ENDING)]


def test_an_assistant_message_whose_content_is_one_text_is_one_message() -> None:
    line = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": "plain"}}

    assert _said(_stream(line, _result())) == [
        ("assistant_message", "plain"),
        ("run_ended", _ENDING),
    ]


@pytest.mark.parametrize(
    "block",
    [{"type": "text", "text": 3}, {"type": "image", "text": "not said"}],
    ids=["text that is no text", "an image"],
)
def test_a_block_that_is_no_text_and_no_call_is_no_event(block: dict[str, Any]) -> None:
    assert _said(_stream(_assistant(block), _result())) == [("run_ended", _ENDING)]


def test_a_user_message_s_blocks_before_its_tool_result_do_not_hide_it() -> None:
    line = _tool_result("toolu_a", "x")
    line["message"]["content"].insert(0, {"type": "text", "text": "a system note"})

    assert _said(_stream(line, _result())) == [
        ("tool_result", "[toolu_a] x"),
        ("run_ended", _ENDING),
    ]


def test_what_a_tool_returned_in_text_blocks_is_joined_by_newlines() -> None:
    blocks = [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]

    assert _said(_stream(_tool_result("toolu_a", blocks), _result()))[0] == (
        "tool_result",
        "[toolu_a] first\nsecond",
    )


@pytest.mark.parametrize(
    ("content", "said"),
    [
        ([{"type": "image", "source": "not kept"}], "[image]"),
        ([{"type": "image", "text": "not said"}], "[image]"),
        ([{"type": "text", "text": 3}], "[text]"),
        ([{"source": "not kept"}], "[block]"),
        (None, ""),
        (42, "42"),
        ("done X\n", "done X"),
    ],
    ids=[
        "an image",
        "an image with a text field",
        "text that is no text",
        "a block with no type",
        "nothing",
        "a number",
        "a newline after an X",
    ],
)
def test_what_a_tool_returned_in_another_shape_is_said_as_text(content: Any, said: str) -> None:
    assert _said(_stream(_tool_result("toolu_a", content), _result()))[0] == (
        "tool_result",
        f"[toolu_a] {said}",
    )


def test_a_long_line_that_is_no_json_is_cut_with_a_note_of_its_own() -> None:
    assert _said(_stream("x" * 3_000, _result()))[0] == (
        "unparsed",
        "x" * _KEPT + "\n[line truncated: 1,000 more characters not kept]",
    )


def test_a_denied_call_with_a_long_input_is_cut_with_a_note() -> None:
    stream = _result(
        permission_denials=[
            {
                "tool_name": "Write",
                "tool_use_id": "toolu_d",
                "tool_input": {"content": "y" * 50_000},
            }
        ]
    )
    whole = '[toolu_d] Write {"content": "' + "y" * 50_000 + '"}'

    assert _said(_stream(stream))[0] == (
        "permission_denied",
        whole[:_KEPT] + "\n[tool input truncated: 48,031 more characters not kept]",
    )


def test_what_a_subagent_with_no_id_said_names_it_unnamed() -> None:
    line = _assistant(_text("In the subagent."), parent="toolu_parent")

    assert _said(_stream(line, _result()))[0] == (
        "assistant_message",
        "subagent unnamed, started by the call toolu_parent: In the subagent.",
    )


def test_an_answer_that_is_no_text_adds_no_line_and_raises_nothing() -> None:
    assert _said(_stream(_result(result=["not", "text"]))) == [
        ("run_ended", _ENDING.split("\n")[0])
    ]


# --- the version off its bundle -----------------------------------------------------------------


@pytest.mark.parametrize("version", ["2.1.3", " 2.1.3 ", "2.1.3-beta.1"])
def test_the_version_of_claude_code_is_read_off_its_bundle_s_package_json(
    tmp_path: Path, version: str
) -> None:
    """A run that gives a harness no version asks its adapter for the one in the bundle: the
    ``version`` of the ``package.json`` at the bundle's root, as the npm package has it, cut of
    the space about it. No bundle there, or a bundle with no package.json, says none."""
    bundle = tmp_path / "claude-code"
    adapter = ClaudeCodeAdapter(_spec())

    assert adapter.bundle_version(str(bundle)) is None, "no bundle there"
    bundle.mkdir()
    assert adapter.bundle_version(str(bundle)) is None, "no package.json there"
    (bundle / "package.json").write_text(
        json.dumps({"name": "@anthropic-ai/claude-code", "version": version}), encoding="utf-8"
    )
    assert adapter.bundle_version(str(bundle)) == version.strip()


@pytest.mark.parametrize(
    ("held", "how"),
    [
        (b"not json", "no JSON"),
        (b"[]", "no object"),
        (b'{"name": "@anthropic-ai/claude-code"}', "names no version"),
        (b'{"version": 2}', "a number"),
        (b'{"version": null}', "nothing"),
        (b'{"version": "  "}', "blank"),
        (b'{"version": "\xff\xfe"}', "no UTF-8"),
        (b'{"version": "1.0", "x": ' + b"[" * 10_000 + b"]" * 10_000 + b"}", "too deep"),
        (b'{"version": "\\ud800"}', "a lone surrogate"),
        (b'{"version": "2.1\\u00003"}', "a null character"),
        (b'{"version": "2.1\\n3"}', "a line break inside"),
        (b'{"version": ["2.1.3"]}', "a list"),
        (b'{"version": ["2.1.3", "2.1.4"]}', "a longer list"),
    ],
)
def test_a_package_json_that_names_no_version_gives_none(
    tmp_path: Path, held: bytes, how: str
) -> None:
    """A package.json is whatever was put in the bundle. Where it names no version — it is no
    JSON, no object, or its ``version`` is no text or is blank — or cannot be read, none is
    read, and nothing raises."""
    (tmp_path / "package.json").write_bytes(held)

    assert ClaudeCodeAdapter(_spec()).bundle_version(str(tmp_path)) is None, how


def test_a_package_json_that_cannot_be_read_gives_none(tmp_path: Path) -> None:
    """A package.json that is a directory, as a bundle may have in place of a file, is not
    one: none is read, and nothing raises."""
    (tmp_path / "package.json").mkdir()

    assert ClaudeCodeAdapter(_spec()).bundle_version(str(tmp_path)) is None


# a version as any JSON value has it: text of any character, with and without the space about
# it, a number, nothing, a list — after anything at all, and before anything at all
_spaced = st.one_of(
    st.text(alphabet=st.characters(min_codepoint=0, max_codepoint=0x10FFFF), max_size=24),
    st.text(max_size=24).map(lambda one: f" {one} "),
    st.text(max_size=24).map(lambda one: f"\n{one}\t"),
)
_values = st.one_of(
    _spaced,
    st.integers(),
    st.booleans(),
    st.none(),
    st.lists(st.text(max_size=4), max_size=3),
)


@settings(max_examples=300, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    value=_values,
    before=st.binary(max_size=16),
    after=st.one_of(st.just(b""), st.binary(max_size=16)),
)
def test_whatever_version_a_bundle_s_package_json_names_it_is_read_whole_or_none_is(
    tmp_path: Path, value: object, before: bytes, after: bytes
) -> None:
    """A bundle's package.json may hold any bytes, and name any value as the version: the hook
    reads a version that is text a page can show, cut of the space about it and holding no
    character that is none, and none for any other value, and raises at nothing. Kills the
    mutants of the reading that give a version back with the space about it, that take a blank
    one for one, and that let a control character through. A lone surrogate and a line break
    are held by the examples, and so are a list read as a version or its first taken for one,
    and one error caught alone."""
    (tmp_path / "package.json").write_bytes(
        before + b'{"version": ' + _written(value) + b"}" + after
    )

    found = ClaudeCodeAdapter(_spec()).bundle_version(str(tmp_path))

    assert found is None or (isinstance(found, str) and _whole(found))


def _written(value: object) -> bytes:
    """``value`` as JSON writes it."""
    return json.dumps(value).encode("utf-8")


def _whole(found: str) -> bool:
    """Whether a version is one a page can show as it stands: not blank, cut of the space about
    it, and holding no character that is none."""
    return bool(found) and found == found.strip() and found.isprintable()


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_a_package_json_written_in_another_of_json_s_encodings_is_read_as_well(
    tmp_path: Path, encoding: str
) -> None:
    """JSON tells the encoding of its text by its bytes — UTF-8, and UTF-16 and UTF-32 with or
    without a byte order — so the manifest is read as bytes, and one written in any of them is
    read. Kills the mutant that reads it as text in the locale's encoding."""
    (tmp_path / "package.json").write_bytes(json.dumps({"version": "2.1.3"}).encode(encoding))

    assert ClaudeCodeAdapter(_spec()).bundle_version(str(tmp_path)) == "2.1.3"


def test_a_package_json_that_is_a_pipe_is_not_waited_on(tmp_path: Path) -> None:
    """A pipe stands where a file would and has nothing to read until something writes to it.
    The hook reads no version there and does not wait for a writer, so a run is planned and
    not hung. Kills the mutant that opens whatever stands there."""
    os.mkfifo(tmp_path / "package.json")
    answered: list[str | None] = []
    asking = threading.Thread(
        target=lambda: answered.append(ClaudeCodeAdapter(_spec()).bundle_version(str(tmp_path))),
        daemon=True,
    )
    asking.start()
    asking.join(timeout=5)

    assert answered == [None]


def test_a_bundle_path_the_system_will_not_name_gives_none(tmp_path: Path) -> None:
    """A path is not always one the system will look up: a part of it longer than it names
    raises its own error, before any file is opened. None is read there, as where no file is,
    and nothing raises — the error is the system's, as one of a file that cannot be opened
    is. Kills the reading that asks whether it is a file outside the guard."""
    bundle = tmp_path / ("long" * 100)
    assert len(bundle.name) > 255

    try:
        found: object = ClaudeCodeAdapter(_spec()).bundle_version(str(bundle))
    except OSError as error:
        found = f"it raised {type(error).__name__}"

    assert found is None
