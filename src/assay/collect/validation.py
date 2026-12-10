"""A/B/C validation of one candidate (COLLECTOR 5.5, 5.6): the runner contract and results.

``validate`` runs the test command on the three trees — A (base) once as a smoke run,
then B (base + test patch) and C (base + both patches) ``flake_runs`` times each — and
compares the parsed statuses into the fail-to-pass, pass-to-pass, fail-to-fail and
varying lists. Test ids are compared by their folded key and published under the
spelling of the first C run. Every runner failure, a run that reports no test case
(``build_failure``, whatever its exit code), unreadable report, pre-fix collection
error, per-run collection error in C, pre-fix import skip that no C run repeats, or
suspicious status transition rejects the candidate, naming the offending test ids;
only a candidate whose C runs pass every former failure in every repeat without
flaking is validated, so the three gates hold on every :class:`Validated`. A source
may ask (``build_failure_as_fail``) that a test missing from every B run be excused
when every B run reports its package as failed to build, and be read from A then.
Under
``flake_policy: test`` (E7) a test whose status varies across the repeats is instead
pruned from the fail-to-pass and pass-to-pass lists — named on the result, and the
gates hold on the tests that remain.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol, cast

from assay.collect.runlog import RunLog
from assay.parsers import LogParser, parser_for
from assay.parsers.junit_xml import DuplicateTestIds
from assay.parsers.pytest_json import (
    ParsedLog,
    TestStatus,
    UnparseableLog,
    normalize_test_id,
)

DETAIL_LIMIT = 1000
# The rejection of a run that reported no test case at all, whatever its exit code.
BUILD_FAILURE = "build_failure"
_EXIT_125_DETAIL = "exit code 125: the environment could not be installed or started"
_ABNORMAL_TRANSITIONS: frozenset[tuple[TestStatus, TestStatus]] = frozenset(
    {
        (TestStatus.PASSED, TestStatus.NONE),
        (TestStatus.PASSED, TestStatus.SKIPPED),
        (TestStatus.NONE, TestStatus.FAILED),
        (TestStatus.SKIPPED, TestStatus.FAILED),
    }
)


class RunnerTimeout(Exception):
    """The runner killed a run that went over its time box."""

    def __init__(self, message: str, output: str = "") -> None:
        super().__init__(message)
        self.output = output


class RunnerInstallError(Exception):
    """The runner could not install or start the environment for a run."""


class ReportFileMissing(RuntimeError):
    """The test command exited without writing the report file ``report_path`` names.

    ``exit_code`` and ``log`` are what the command answered: a caller that keeps them
    for the run finds them here, since the report itself is what is missing.
    """

    def __init__(self, path: str, exit_code: int, log: str) -> None:
        super().__init__(f"the test command wrote no report file at {path}")
        self.path = path
        self.exit_code = exit_code
        self.log = log


class ReportFileRunner(Protocol):
    """A :class:`TestRunner` that also reads a run's report from a file in the container:
    handed ``report_path``, the log it returns is that file's text, and it raises
    :class:`ReportFileMissing` when the command wrote none."""

    __test__: ClassVar[bool] = False

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
    ) -> tuple[int, str]: ...


class _Runner(Protocol):
    """The call every runner takes, be it a :class:`TestRunner` or the grader's own."""

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]: ...


def run_tests(
    runner: _Runner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    report_path: str | None = None,
) -> tuple[int, str]:
    """One runner call. With a report file named, the runner is asked to read the run's
    report from it: a runner that cannot is a programming error, and Python names it."""
    if report_path is None:
        return runner.run(image_digest, tree, test_cmd, timeout)
    return cast(ReportFileRunner, runner).run(
        image_digest, tree, test_cmd, timeout, report_path=report_path
    )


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
    excused_tests: Mapping[str, str] = field(default_factory=dict)
    flake_pruned: bool = False
    flake_pruned_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rejected:
    """A candidate turned down: why (``code``), at which step, and the evidence.

    A detail longer than :data:`DETAIL_LIMIT` characters is cut to the limit,
    ending in ``...``, so a rejection naming hundreds of tests stays one line.
    """

    code: str
    step: str
    detail: str
    runs: tuple[RunLog, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        if len(self.detail) > DETAIL_LIMIT:
            object.__setattr__(self, "detail", self.detail[: DETAIL_LIMIT - 3] + "...")


def describe(rejection: Rejected) -> str:
    raise NotImplementedError


def _run_parsed(
    runner: TestRunner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    step: str,
    parser: LogParser,
    report_path: str | None = None,
) -> ParsedLog | Rejected:
    """One runner call and its parsed log, or the rejection the run earned."""
    try:
        exit_code, log = run_tests(runner, image_digest, tree, test_cmd, timeout, report_path)
    except RunnerTimeout as error:
        return Rejected("timeout", step, str(error))
    except RunnerInstallError as error:
        return Rejected("env_install", step, str(error))
    except ReportFileMissing as error:
        # Whatever the exit code: a run that left no report reported no test case.
        return Rejected(BUILD_FAILURE, step, str(error))
    if exit_code == 125:
        return Rejected("env_install", step, _EXIT_125_DETAIL)
    try:
        return parser.parse(log)
    except DuplicateTestIds as error:
        return Rejected("duplicate_tests", step, str(error))
    except UnparseableLog as error:
        # Whatever the exit code: a run that reported no test case built nothing to test.
        code = BUILD_FAILURE if error.no_test_cases else "unparseable_log"
        return Rejected(code, step, str(error))


def _build_markers(entry: ParsedLog) -> dict[str, str]:
    """A run's build-failure markers, by test id: each the package it names.

    A marker is a failed case of an empty classname that a testsuite with a name
    encloses: the report named it by the testsuite alone, which is the package that
    failed to build. gotestsum writes one for a Go package that does not compile. A
    case the report gave a classname is no marker, whatever that classname is: a
    package's own tests carry the package as theirs, and fail for their own reasons.
    """
    markers: dict[str, str] = {}
    by_suite = set(entry.named_by_suite)
    for test_id, status in entry.statuses.items():
        suite = entry.suites.get(test_id, "")
        if status is TestStatus.FAILED and suite and test_id in by_suite:
            markers[test_id] = suite
    return markers


def _excused(
    differing: set[str],
    keyed: Sequence[Mapping[str, TestStatus]],
    markers: Sequence[Mapping[str, str]],
    flake_runs: int,
) -> dict[str, str]:
    """The keys among ``differing`` that every B run's marker excuses, each with the
    package its marker names.

    A key no B run has and every C run has is excused when every B run holds a marker
    for the package of that key: the part of the key before its last ``::``. A key
    some B run has, some C run lacks, or whose package a single B run built, is left
    among the differing, to be refused.
    """
    excused: dict[str, str] = {}
    before, after = keyed[:flake_runs], keyed[flake_runs:]
    for key in differing:
        if any(key in run for run in before) or not all(key in run for run in after):
            continue
        package = key.rsplit("::", 1)[0]
        built = [
            any(normalize_test_id(suite) == package for suite in run.values()) for run in markers
        ]
        if all(built):
            excused[key] = next(
                suite for suite in markers[0].values() if normalize_test_id(suite) == package
            )
    return excused


def _first_spellings(runs: Sequence[ParsedLog]) -> dict[str, str]:
    """Each fold key of the runs mapped to the first spelling it was reported under."""
    first: dict[str, str] = {}
    for entry in runs:
        for test_id in entry.statuses:
            first.setdefault(normalize_test_id(test_id), test_id)
    return first


def validate(
    runner: TestRunner,
    *,
    image_digest: str,
    trees: Trees,
    test_cmd: Sequence[str],
    timeout: timedelta,
    flake_runs: int,
    flake_policy: str = "instance",
    log_parser: str = "pytest_json",
    report_path: str | None = None,
    build_failure_as_fail: bool = False,
) -> Validated | Rejected:
    """Run A once, B and C ``flake_runs`` times, then compare the statuses into the lists.

    An unknown ``log_parser`` rejects at step A as ``unsupported_log_parser`` before any
    runner call. A is a smoke run whose log is read only for a test excused by a build
    failure. With a ``report_path``, every
    B/C run's log is the text of that file in the container, which the runner reads back
    (a run that left no file rejects as ``build_failure``, naming it); A asks for the file
    when ``build_failure_as_fail`` is on, since its log is read then, and for none
    otherwise. Every B/C log is parsed with
    the registered parser — a log with no test case rejects as ``build_failure`` whatever
    the exit code, repeated test ids as ``duplicate_tests``, a report that cannot be read
    as ``unparseable_log`` — and a rejection of any kind stops the validation at
    once, with no further runner call. With ``build_failure_as_fail``, a B run's
    build-failure markers (a failed case of an empty classname in a testsuite named
    for a package) are no tests of the comparison, and a test that no B run reports
    is excused when every B run holds one for its package: its status before the fix
    is then the base run's — absent, so failing, when the base does not have it. A's
    log is read only for an excused test, and refuses as ``unparseable_log`` at A
    when it cannot be. A B run that
    fails to collect rejects as ``tests_reference_new_symbols``; a C run that fails to
    collect rejects as ``unstable_test_ids``. An import skip in B is judged after C:
    one that no C run repeats rejects as ``tests_reference_new_symbols``, one every C
    run repeats is carried into the compare like any skip. The compare then folds ids
    with :func:`normalize_test_id`: two spellings of one test in a single run reject
    as a case collision, and keys that some run lacks reject as unstable test ids.
    Every list, ``f2p_from`` key and detail is published under the spelling of the
    first C run. The remaining checks run in precedence order: flaky tests — including
    any id a run itself reported twice with two different outcomes — regressions,
    abnormal transitions, and finally the absence of any fail-to-pass test. A flaky
    test rejects under ``instance``; under ``test`` it is pruned from both lists and
    named in ``flake_pruned_tests``, and the result is validated when at least one
    fail-to-pass test remains.
    """
    if flake_policy not in ("instance", "test"):
        raise ValueError(f"unsupported flake policy: {flake_policy!r} (only 'instance' or 'test')")
    if flake_runs < 1:
        raise ValueError(f"flake_runs must be at least 1, got {flake_runs}")
    parser = parser_for(log_parser)
    if parser is None:
        return Rejected("unsupported_log_parser", "A", f"unsupported log parser: {log_parser!r}")

    # Step A is a smoke run: its exceptions and exit code reject, and its log is read only
    # for a test excused by a build failure. Asked for that, the base run's report comes
    # from the file the other runs read theirs from, and a run that left none built nothing.
    try:
        smoke_code, smoke_log = run_tests(
            runner,
            image_digest,
            trees.base,
            test_cmd,
            timeout,
            report_path if build_failure_as_fail else None,
        )
    except RunnerTimeout as error:
        return Rejected("timeout", "A", str(error))
    except RunnerInstallError as error:
        return Rejected("env_install", "A", str(error))
    except ReportFileMissing as error:
        return Rejected(BUILD_FAILURE, "A", str(error))
    if smoke_code == 125:
        return Rejected("env_install", "A", _EXIT_125_DETAIL)

    before: list[ParsedLog] = []
    for _ in range(flake_runs):
        parsed = _run_parsed(
            runner, image_digest, trees.with_tests, test_cmd, timeout, "B", parser, report_path
        )
        if isinstance(parsed, Rejected):
            return parsed
        if parsed.collection_errors:
            failed = ", ".join(sorted(parsed.collection_errors))
            return Rejected("tests_reference_new_symbols", "B", f"collection failed for: {failed}")
        before.append(parsed)

    after: list[ParsedLog] = []
    for _ in range(flake_runs):
        parsed = _run_parsed(
            runner, image_digest, trees.with_fix, test_cmd, timeout, "C", parser, report_path
        )
        if isinstance(parsed, Rejected):
            return parsed
        if parsed.collection_errors:
            failed = ", ".join(sorted(parsed.collection_errors))
            return Rejected("unstable_test_ids", "C", f"collection failed for: {failed}")
        after.append(parsed)

    # An import skip in B is judged once C is known: an id the fix makes skippable
    # again skips in C too, while one C runs — or skips for another reason — means
    # the tests reference symbols that only the fix defines.
    b_skips: dict[str, str] = {}
    for entry in before:
        for skipped in entry.import_skips:
            b_skips.setdefault(normalize_test_id(skipped), skipped)
    c_skips = {normalize_test_id(skipped) for entry in after for skipped in entry.import_skips}
    unrepeated = sorted(b_skips[key] for key in b_skips if key not in c_skips)
    if unrepeated:
        return Rejected(
            "tests_reference_new_symbols",
            "B",
            "skipped by a failed import: " + ", ".join(unrepeated),
        )

    runs = (*before, *after)
    # A build-failure marker is no test. Asked to, the comparison leaves the B runs'
    # markers out; unasked, they are ids like any other, which C never reports.
    markers = [_build_markers(entry) for entry in before] if build_failure_as_fail else ()
    keyed: list[dict[str, TestStatus]] = [
        {
            normalize_test_id(test_id): status
            for test_id, status in entry.statuses.items()
            if not (index < len(markers) and test_id in markers[index])
        }
        for index, entry in enumerate(runs)
    ]
    # The published spelling of a test is the first C run's; a key no C run has
    # keeps the spelling of the first run that reported it at all.
    stored: Mapping[str, str] = {**_first_spellings(runs), **_first_spellings(after)}

    # Two spellings of one test inside a single run fold onto each other: a collision.
    for entry in runs:
        folded = {normalize_test_id(test_id) for test_id in entry.statuses}
        if len(folded) != len(entry.statuses):
            return Rejected("unstable_test_ids", "compare", "case_collision")

    # An id one run itself reported twice with two different outcomes is a flake
    # wherever it happens: flaky under its stored spelling, in no other list.
    disputed = {normalize_test_id(test_id) for entry in runs for test_id in entry.disputed}

    union: set[str] = set()
    for key_sets in keyed:
        union.update(key_sets)
    shared = set(union)
    for key_sets in keyed:
        shared &= key_sets.keys()
    excused: dict[str, str] = {}  # the key of an excused test: the package its marker names
    if union != shared:
        differing = union - shared
        if markers:
            excused = _excused(differing, keyed, markers, flake_runs)
        if len(excused) != len(differing):
            unexcused = sorted(stored[key] for key in differing - excused.keys())
            return Rejected("unstable_test_ids", "compare", ", ".join(unexcused))
    at_base: dict[str, TestStatus] = {}
    if excused:
        # An excused test's status before the fix is the base run's, and nothing when
        # the base does not have the test. Only such a test makes A's log be read.
        try:
            smoke = parser.parse(smoke_log)
        except UnparseableLog as error:
            return Rejected("unparseable_log", "A", str(error))
        at_base = {normalize_test_id(test_id): status for test_id, status in smoke.statuses.items()}

    fail_to_pass: list[str] = []
    f2p_from: dict[str, str] = {}
    pass_to_pass: list[str] = []
    fail_to_fail: list[str] = []
    regressions: list[str] = []
    abnormal: list[str] = []
    varying: list[str] = []
    flaky: list[str] = []
    # An excused test is compared like any other: its status before the fix comes from A.
    named = {stored[key]: key for key in shared | excused.keys()}
    for name in sorted(named):
        key = named[name]
        if key in disputed:
            flaky.append(name)
            continue
        if key in excused:
            statuses_before = {at_base.get(key, TestStatus.NONE)}
        else:
            statuses_before = {keyed[i][key] for i in range(flake_runs)}
        statuses_after = {keyed[flake_runs + i][key] for i in range(flake_runs)}
        if len(statuses_before) > 1 or len(statuses_after) > 1:
            # A test that could still pass after the fix is a flake; one that
            # passed before the fix but never passes after it is a regression;
            # one that never passes anywhere is merely unstable, named apart.
            if TestStatus.PASSED in statuses_after:
                flaky.append(name)
            elif TestStatus.PASSED in statuses_before:
                regressions.append(name)
            else:
                varying.append(name)
            continue
        status_before = next(iter(statuses_before))
        status_after = next(iter(statuses_after))
        if status_after is TestStatus.PASSED and status_before is not TestStatus.PASSED:
            fail_to_pass.append(name)
            f2p_from[name] = status_before.value.lower()
        elif status_before is TestStatus.PASSED and status_after is TestStatus.PASSED:
            pass_to_pass.append(name)
        elif status_before is TestStatus.FAILED and status_after is TestStatus.FAILED:
            fail_to_fail.append(name)
        elif status_before is TestStatus.PASSED and status_after is TestStatus.FAILED:
            regressions.append(name)
        elif (status_before, status_after) in _ABNORMAL_TRANSITIONS:
            abnormal.append(f"{name} {status_before.value}->{status_after.value}")
        # else skipped or erroring in both trees and their kin: in no list, no error

    # flake_policy test (E7): the flaky bucket is not a rejection but the prune list —
    # every varying test (and any id a run itself reported twice) is dropped from F2P
    # and P2P alike, named on the result, and the gates hold on the tests that remain.
    pruned = tuple(flaky) if flake_policy == "test" else ()
    if flaky and flake_policy != "test":
        return Rejected("flaky", "compare", ", ".join(flaky))
    if regressions:
        return Rejected("regression", "compare", ", ".join(regressions))
    if abnormal:
        return Rejected("abnormal_transition", "compare", ", ".join(abnormal))
    if not fail_to_pass:
        if pruned:  # pruning emptied the fail-to-pass list: rejected like a flake
            return Rejected("flaky", "compare", ", ".join(pruned))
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
        f2p_from=f2p_from,
        excused_tests={stored[key]: package for key, package in excused.items()},
        flake_pruned=bool(pruned),
        flake_pruned_tests=pruned,
    )
