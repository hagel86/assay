"""A/B/C validation of one candidate (COLLECTOR 5.5, 5.6): the runner contract and results.

``validate`` runs the test command on the three trees — A (base) once as a smoke run,
then B (base + test patch) and C (base + both patches) ``flake_runs`` times each — and
compares the parsed statuses into the fail-to-pass, pass-to-pass, fail-to-fail and
varying lists. Every runner failure, unreadable log, pre-fix collection error or
suspicious status transition rejects the candidate at once, naming the offending test
ids; only a candidate whose C runs pass every former failure in every repeat without
flaking is validated, so the three gates hold on every :class:`Validated`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol

from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog, parse

DETAIL_LIMIT = 1000
_EXIT_125_DETAIL = "exit code 125: the environment could not be installed or started"


class RunnerTimeout(Exception):
    """The runner killed a run that went over its time box."""


class RunnerInstallError(Exception):
    """The runner could not install or start the environment for a run."""


class TestRunner(Protocol):
    """Runs the test command on a tree in an image: ``(exit_code, log)``.

    A run over its time box raises :class:`RunnerTimeout`; an install failure raises
    :class:`RunnerInstallError` or exits 125.
    """

    __test__: ClassVar[bool] = False

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]: ...


@dataclass(frozen=True)
class Trees:
    """The three trees of COLLECTOR 5.5: A base, B base + test patch, C base + both patches."""

    base: Path
    with_tests: Path
    with_fix: Path


@dataclass(frozen=True)
class Validated:
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    fail_to_fail: tuple[str, ...]
    pass_to_fail: tuple[str, ...]
    varying: tuple[str, ...]
    flake_runs: int
    flake_policy: str
    g1_oracle: bool
    g2_pre_fix_failure: bool
    g3_flakiness: bool
    f2p_from: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Rejected:
    code: str
    step: str
    detail: str


def _run_parsed(
    runner: TestRunner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    step: str,
) -> ParsedLog | Rejected:
    """One runner call and its parsed log, or the rejection the run earned."""
    try:
        exit_code, log = runner.run(image_digest, tree, test_cmd, timeout)
    except RunnerTimeout as error:
        return Rejected("timeout", step, str(error))
    except RunnerInstallError as error:
        return Rejected("env_install", step, str(error))
    if exit_code == 125:
        return Rejected("env_install", step, _EXIT_125_DETAIL)
    try:
        return parse(log)
    except UnparseableLog as error:
        return Rejected("unparseable_log", step, str(error))


def validate(
    runner: TestRunner,
    *,
    image_digest: str,
    trees: Trees,
    test_cmd: Sequence[str],
    timeout: timedelta,
    flake_runs: int,
    flake_policy: str = "instance",
) -> Validated | Rejected:
    """Run A once, B and C ``flake_runs`` times, then compare the statuses into the lists.

    A is a smoke run whose log is never read. Every B/C log is parsed; a rejection of
    any kind stops the validation at once, with no further runner call. The compare
    checks run in precedence order: unstable test ids, flaky tests, regressions,
    abnormal transitions, and finally the absence of any fail-to-pass test.
    """
    if flake_policy != "instance":
        raise ValueError(f"unsupported flake policy: {flake_policy!r} (only 'instance')")
    if flake_runs < 1:
        raise ValueError(f"flake_runs must be at least 1, got {flake_runs}")

    # Step A is a smoke run: its exceptions and exit code reject, its log is never parsed.
    try:
        smoke_code, _ = runner.run(image_digest, trees.base, test_cmd, timeout)
    except RunnerTimeout as error:
        return Rejected("timeout", "A", str(error))
    except RunnerInstallError as error:
        return Rejected("env_install", "A", str(error))
    if smoke_code == 125:
        return Rejected("env_install", "A", _EXIT_125_DETAIL)

    before: list[ParsedLog] = []
    for _ in range(flake_runs):
        parsed = _run_parsed(runner, image_digest, trees.with_tests, test_cmd, timeout, "B")
        if isinstance(parsed, Rejected):
            return parsed
        if parsed.collection_errors:
            failed = ", ".join(sorted(parsed.collection_errors))
            return Rejected("tests_reference_new_symbols", "B", f"collection failed for: {failed}")
        before.append(parsed)

    after: list[ParsedLog] = []
    for _ in range(flake_runs):
        parsed = _run_parsed(runner, image_digest, trees.with_fix, test_cmd, timeout, "C")
        if isinstance(parsed, Rejected):
            return parsed
        after.append(parsed)

    runs = (*before, *after)
    union: set[str] = set()
    for entry in runs:
        union.update(entry.statuses)
    shared = set(union)
    for entry in runs:
        shared &= entry.statuses.keys()
    if union != shared:
        return Rejected("unstable_test_ids", "compare", ", ".join(sorted(union - shared)))

    before_sets = {test_id: {entry.statuses[test_id] for entry in before} for test_id in shared}
    after_sets = {test_id: {entry.statuses[test_id] for entry in after} for test_id in shared}

    varying: list[str] = []
    flaky: list[str] = []
    for test_id in sorted(shared):
        statuses_before, statuses_after = before_sets[test_id], after_sets[test_id]
        if len(statuses_before) == 1 and len(statuses_after) == 1:
            continue
        # A test that could still pass after the fix is a flake; one that never
        # does (it only ever fails or errs) is merely unstable, so it is named apart.
        if TestStatus.PASSED in statuses_after:
            flaky.append(test_id)
        else:
            varying.append(test_id)
    if flaky:
        return Rejected("flaky", "compare", ", ".join(flaky))

    fail_to_pass: list[str] = []
    pass_to_pass: list[str] = []
    fail_to_fail: list[str] = []
    pass_to_fail: list[str] = []
    abnormal: list[str] = []
    varying_ids = set(varying)
    for test_id in sorted(shared):
        if test_id in varying_ids:
            continue
        status_before = next(iter(before_sets[test_id]))
        status_after = next(iter(after_sets[test_id]))
        pair = (status_before, status_after)
        if pair == (TestStatus.FAILED, TestStatus.PASSED):
            fail_to_pass.append(test_id)
        elif pair == (TestStatus.PASSED, TestStatus.PASSED):
            pass_to_pass.append(test_id)
        elif pair == (TestStatus.FAILED, TestStatus.FAILED):
            fail_to_fail.append(test_id)
        elif pair == (TestStatus.PASSED, TestStatus.FAILED):
            pass_to_fail.append(test_id)
        elif pair in {
            (TestStatus.SKIPPED, TestStatus.SKIPPED),
            (TestStatus.NONE, TestStatus.NONE),
        }:
            pass  # skipped or erroring in both trees: in no list
        else:
            abnormal.append(f"{test_id} {status_before.value}->{status_after.value}")

    if pass_to_fail:
        return Rejected("regression", "compare", ", ".join(pass_to_fail))
    if abnormal:
        return Rejected("abnormal_transition", "compare", ", ".join(abnormal))
    if not fail_to_pass:
        return Rejected(
            "no_fail_to_pass", "compare", "no test failed before the fix and passed after it"
        )

    return Validated(
        fail_to_pass=tuple(fail_to_pass),
        pass_to_pass=tuple(pass_to_pass),
        fail_to_fail=tuple(fail_to_fail),
        pass_to_fail=(),
        varying=tuple(varying),
        flake_runs=flake_runs,
        flake_policy=flake_policy,
        g1_oracle=True,
        g2_pre_fix_failure=True,
        g3_flakiness=True,
    )
