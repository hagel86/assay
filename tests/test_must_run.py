"""A run in which every test is to run: ``ASSAY_TEST_MUST_RUN=1``, as CI's Docker job is one.

What a Docker test needs is there in that job. A test that skipped there would be one that
did not run, said as nothing. So in such a run it fails. Each test here runs pytest again, in
this process, on a file of its own, with the repository's conftest as its plugin.
"""

from __future__ import annotations

import conftest
import pytest

_MUST_RUN = "ASSAY_TEST_MUST_RUN"
_MISSED = "docker CLI is not installed"
_SKIPS = f"import pytest\n\n\ndef test_one():\n    pytest.skip({_MISSED!r})\n"
# The whole file is given up before any test in it is collected.
_GIVEN_UP = "openshell is not on the PATH"
_SKIPS_WHOLE = (
    "import pytest\n\n"
    f"pytest.skip({_GIVEN_UP!r}, allow_module_level=True)\n\n\n"
    "def test_one(): ...\n"
)
_EXPECTS_TO_FAIL = "import pytest\n\n\n@pytest.mark.xfail\ndef test_one():\n    assert 0\n"


def _run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, file: str, *, must_run: bool = True
) -> pytest.RunResult:
    """What pytest says of a project with ``file`` and nothing else."""
    pytester.makepyfile(test_one=file)
    if must_run:
        monkeypatch.setenv(_MUST_RUN, "1")
    else:
        monkeypatch.delenv(_MUST_RUN, raising=False)
    return pytester.runpytest_inprocess(plugins=[conftest])


def test_a_test_that_skips_fails_the_run_and_says_why_it_skipped(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(pytester, monkeypatch, _SKIPS)

    assert run.ret == 1, run.stdout.str()
    run.assert_outcomes(failed=1)
    run.stdout.fnmatch_lines([f"*it skipped, and every test was to run in this one: {_MISSED}*"])


def test_without_that_a_skip_stays_a_skip(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(pytester, monkeypatch, _SKIPS, must_run=False)

    assert run.ret == 0, run.stdout.str()
    run.assert_outcomes(skipped=1)


def test_a_file_given_up_whole_is_an_error_of_collection(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Counted as skipped, a file of tests that never ran would pass for one that had.
    run = _run(pytester, monkeypatch, _SKIPS_WHOLE)

    assert run.ret == 2, run.stdout.str()
    run.stdout.fnmatch_lines(
        [
            f"*it was given up whole, and every test was to run in this one: {_GIVEN_UP}*",
            "*1 error during collection*",
        ]
    )


def test_a_failure_that_was_expected_is_left_alone(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It ran, and failed as it was meant to: it is no test left undone.
    run = _run(pytester, monkeypatch, _EXPECTS_TO_FAIL)

    assert run.ret == 0, run.stdout.str()
    run.assert_outcomes(xfailed=1)
