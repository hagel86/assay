"""The scripted fake ``TestRunner``: answers in order, records every call."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest

from assay.collect.validation import RunnerInstallError, RunnerTimeout
from assay.testing.fake_testrunner import FakeTestRunner, RunnerCall

TIMEOUT = timedelta(minutes=15)


def run(runner: FakeTestRunner, name: str = "t") -> tuple[int, str]:
    return runner.run("sha256:abc", Path(name), ["pytest", "-q"], TIMEOUT)


def raised(call: Callable[[], object], kind: type[BaseException]) -> BaseException:
    """The exception ``call`` raises, so a missing raise is an assertion failure, not a crash."""
    try:
        call()
    except BaseException as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


def test_it_answers_each_call_with_the_next_scripted_result() -> None:
    runner = FakeTestRunner([(0, "first"), (1, "second"), (125, "third")])

    assert [run(runner), run(runner), run(runner)] == [(0, "first"), (1, "second"), (125, "third")]


def test_it_records_every_call_with_its_arguments_in_order() -> None:
    runner = FakeTestRunner([(0, ""), (0, "")])

    runner.run("sha256:one", Path("/trees/a"), ["pytest", "-x"], timedelta(seconds=30))
    runner.run("sha256:two", Path("/trees/b"), ("make", "test"), timedelta(minutes=2))

    assert runner.calls == [
        RunnerCall("sha256:one", Path("/trees/a"), ("pytest", "-x"), timedelta(seconds=30)),
        RunnerCall("sha256:two", Path("/trees/b"), ("make", "test"), timedelta(minutes=2)),
    ]


def test_a_scripted_timeout_is_raised_and_the_call_is_still_recorded() -> None:
    runner = FakeTestRunner([RunnerTimeout("too slow")])

    error = raised(lambda: run(runner), RunnerTimeout)

    assert str(error) == "too slow"
    assert len(runner.calls) == 1


def test_a_scripted_install_error_is_raised_in_its_turn() -> None:
    runner = FakeTestRunner([(0, "ok"), RunnerInstallError("no wheel")])

    assert run(runner) == (0, "ok")
    error = raised(lambda: run(runner), RunnerInstallError)

    assert str(error) == "no wheel"


def test_a_call_past_the_end_of_the_script_fails_and_is_recorded() -> None:
    runner = FakeTestRunner([(0, "only")])
    run(runner)

    error = raised(lambda: run(runner, "extra"), AssertionError)

    assert "2" in str(error)
    assert [call.tree for call in runner.calls] == [Path("t"), Path("extra")]


def test_two_runners_do_not_share_their_script_or_their_calls() -> None:
    one = FakeTestRunner([(0, "one")])
    two = FakeTestRunner([(0, "two")])

    assert run(one) == (0, "one")
    assert run(two) == (0, "two")
    assert len(one.calls) == len(two.calls) == 1
