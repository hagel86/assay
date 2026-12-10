"""A/B/C validation of one candidate (COLLECTOR 5.5, 5.6): the runner contract and results.

``validate`` runs the test command on the three trees — A (base) once as a smoke run,
then B (base + test patch) and C (base + both patches) ``flake_runs`` times each — and
compares the parsed statuses into the fail-to-pass, pass-to-pass, fail-to-fail and
varying lists. Test ids are compared by their folded key and published under the
spelling of the first C run. Every runner failure, a run that reports no test case
(among runs that reported: ``build_failure``, whatever its exit code; a state whose
every run does: ``setup_failed``, naming the state, as a state whose every run is
nothing but build-failure markers), unreadable report, pre-fix collection
error, per-run collection error in C, pre-fix import skip that no C run repeats, or
suspicious status transition rejects the candidate, naming the offending test ids;
only a candidate whose C runs pass every former failure in every repeat without
flaking is validated, so the three gates hold on every :class:`Validated`. A source
may ask (``build_failure_as_fail``) that a test missing from every B run be excused
when every B run reports its package as failed to build, and be read from A then.
Under
``flake_policy: test`` (E7) a test whose status varies across the repeats is instead
pruned from the fail-to-pass and pass-to-pass lists — named on the result, and the
gates hold on the tests that remain. A rejection carries every run made before it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol, cast

from assay.collect.runlog import SETUP_FAILED, RunLog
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
    """The runner killed a run that went over its time box.

    ``output`` is what the test command printed before that, as far as the runner
    could keep it; empty when it kept nothing.
    """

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
    :class:`ReportFileMissing` when the command wrote none. Handed ``on_output`` too, it
    calls it once with what the test command printed, which is then not the log."""

    __test__: ClassVar[bool] = False

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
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
    on_output: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """One runner call. With a report file named, the runner is asked to read the run's
    report from it: a runner that cannot is a programming error, and Python names it.
    ``on_output``, when given, is called with what the test command printed: the log
    itself when no report file is named, and otherwise what the runner hands back
    beside the file's text."""
    if report_path is None:
        code, log = runner.run(image_digest, tree, test_cmd, timeout)
        if on_output is not None:
            on_output(log)
        return code, log
    return cast(ReportFileRunner, runner).run(
        image_digest, tree, test_cmd, timeout, report_path=report_path, on_output=on_output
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
    ``runs`` is every test run made before the rejection, each with what it
    answered; two rejections are compared by code, step and detail alone.
    """

    code: str
    step: str
    detail: str
    runs: tuple[RunLog, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        if len(self.detail) > DETAIL_LIMIT:
            object.__setattr__(self, "detail", self.detail[: DETAIL_LIMIT - 3] + "...")


def describe(rejection: Rejected) -> str:
    """The rejection in one line, no longer than a detail: its kind in brackets, then each
    run that is its doing — the state once, and the run's number, exit code and what was
    the matter with it — or, when no one run is, where it was found."""
    line = f"[{rejection.code.replace('_', ' ')}] "
    faults = [run for run in rejection.runs if run.problem]
    if not faults:
        where = "after the runs" if rejection.step == "compare" else f"state {rejection.step}"
        line += f"{where}: {rejection.detail}"
    else:
        said = []
        for index, run in enumerate(faults):
            where = f"state {run.state} " if index == 0 else ""
            answered = "" if run.exit_code is None else f"exit {run.exit_code}, "
            said.append(f"{where}run {run.run}: {answered}{run.problem}")
        line += "; ".join(said)
    if len(line) > DETAIL_LIMIT:
        line = line[: DETAIL_LIMIT - 3] + "..."
    return line


def _kept_run(
    runner: TestRunner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    state: str,
    number: int,
    runs: list[RunLog],
    report_path: str | None = None,
) -> tuple[int, str] | Rejected:
    """One runner call, the ``number``-th of state ``state``, kept in ``runs`` with what it
    answered: the call's answer, or the rejection the call earned.

    What a run keeps is what the test command printed and, when its report was read from
    a file, that file's text after a line naming the file.
    """
    printed: list[str] = []
    try:
        exit_code, log = run_tests(
            runner,
            image_digest,
            tree,
            test_cmd,
            timeout,
            report_path,
            None if report_path is None else printed.append,
        )
    except RunnerTimeout as error:
        runs.append(RunLog(state, number, None, error.output, str(error)))
        return Rejected("timeout", state, str(error))
    except RunnerInstallError as error:
        runs.append(RunLog(state, number, None, "", str(error)))
        return Rejected("env_install", state, str(error))
    except ReportFileMissing as error:
        # Whatever the exit code: a run that left no report reported no test case.
        runs.append(RunLog(state, number, error.exit_code, error.log, str(error)))
        return Rejected(BUILD_FAILURE, state, str(error))
    kept = log
    if report_path is not None:
        kept = f"{printed[0]}\n--- report file: {report_path} ---\n{log}"
    if exit_code == 125:
        runs.append(RunLog(state, number, 125, kept, _EXIT_125_DETAIL))
        return Rejected("env_install", state, _EXIT_125_DETAIL)
    runs.append(RunLog(state, number, exit_code, kept))
    return exit_code, log


def _blamed(runs: list[RunLog], rejection: Rejected) -> Rejected:
    """``rejection``, laid at the feet of the last run kept: that run says why."""
    runs[-1] = replace(runs[-1], problem=rejection.detail)
    return rejection


def _run_parsed(
    runner: TestRunner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    state: str,
    number: int,
    parser: LogParser,
    runs: list[RunLog],
    report_path: str | None = None,
) -> ParsedLog | Rejected:
    """Runner call ``number`` of state ``state`` and its parsed log, or the rejection the
    run earned — laid at the run's feet, since the run alone is its doing."""
    answer = _kept_run(
        runner, image_digest, tree, test_cmd, timeout, state, number, runs, report_path
    )
    if isinstance(answer, Rejected):
        return _blamed(runs, answer)
    try:
        return parser.parse(answer[1])
    except DuplicateTestIds as error:
        return _blamed(runs, Rejected("duplicate_tests", state, str(error)))
    except UnparseableLog as error:
        # Whatever the exit code: a run that reported no test case built nothing to test.
        code = BUILD_FAILURE if error.no_test_cases else "unparseable_log"
        return _blamed(runs, Rejected(code, state, str(error)))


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


def _whole_run_markers(entry: ParsedLog) -> bool:
    """Whether every case the run reported is a build-failure marker: a package that did
    not build, or the fallback case a test command wrote when nothing could run."""
    markers = _build_markers(entry)
    return bool(markers) and len(markers) == len(entry.statuses)


_NO_CASE = "every run of the state reported no test case"
_ONLY_MARKERS = "every run of the state reported nothing but build-failure markers"


def _state_failure(
    state: str,
    parsed: Sequence[ParsedLog],
    invalid: Sequence[Rejected],
    runs: list[RunLog],
    markers_are_tests: bool,
) -> Rejected | None:
    """Why every run of ``state`` was no test run, when it was none, with each of its runs
    in ``runs`` marked with why; None when the state is no such failure.

    Every run of the state reporting no test case is a setup failure, and so is every run
    of it reporting nothing but build-failure markers — in C always; in B only while
    markers count as tests (``markers_are_tests``, a source that has not asked for
    ``build_failure_as_fail``, whose rule reads B's markers instead). One run among others
    that reported nothing is a ``build_failure``.
    """
    if invalid:
        if not parsed:
            return Rejected(SETUP_FAILED, state, _NO_CASE)
        return Rejected(BUILD_FAILURE, state, invalid[0].detail)
    if not parsed or (state == "B" and not markers_are_tests):
        return None
    if not all(_whole_run_markers(entry) for entry in parsed):
        return None
    for offset, entry in enumerate(reversed(parsed), start=1):
        markers = ", ".join(sorted(_build_markers(entry)))
        runs[-offset] = replace(
            runs[-offset], problem=f"nothing but a build-failure marker: {markers}"
        )
    return Rejected(SETUP_FAILED, state, _ONLY_MARKERS)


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
    the registered parser — a log with no test case is a run that reported nothing,
    repeated test ids reject as ``duplicate_tests``, a report that cannot be read
    as ``unparseable_log`` — and every other rejection stops the validation at
    once, with no further runner call. A run that reported nothing does not stop
    the runs of its state still to come: every run of B or C reporting no test
    case rejects as ``setup_failed`` with the state named, and one among runs that
    reported is a ``build_failure``. Every run of a state reporting nothing but
    build-failure markers — a failed case of an empty classname in a testsuite named
    for a package, and no other case — is a ``setup_failed`` too: in C always, in B
    only with ``build_failure_as_fail`` off. With it on, B's markers are no tests of
    the comparison, and a test that no B run reports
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
    fail-to-pass test remains. A rejection carries every test run made before it
    (:class:`RunLog`): its state, its number, its exit code, what it printed, and why
    where the run is the rejection's own doing.
    """
    if flake_policy not in ("instance", "test"):
        raise ValueError(f"unsupported flake policy: {flake_policy!r} (only 'instance' or 'test')")
    if flake_runs < 1:
        raise ValueError(f"flake_runs must be at least 1, got {flake_runs}")
    parser = parser_for(log_parser)
    if parser is None:
        return Rejected("unsupported_log_parser", "A", f"unsupported log parser: {log_parser!r}")
    runs: list[RunLog] = []
    outcome = _validate(
        runner,
        image_digest=image_digest,
        trees=trees,
        test_cmd=test_cmd,
        timeout=timeout,
        flake_runs=flake_runs,
        flake_policy=flake_policy,
        parser=parser,
        report_path=report_path,
        build_failure_as_fail=build_failure_as_fail,
        runs=runs,
    )
    if isinstance(outcome, Rejected):
        return replace(outcome, runs=tuple(runs))
    return outcome


def _state_runs(
    runner: TestRunner,
    image_digest: str,
    tree: Path,
    test_cmd: Sequence[str],
    timeout: timedelta,
    state: str,
    *,
    flake_runs: int,
    parser: LogParser,
    runs: list[RunLog],
    report_path: str | None,
    collection_error: str,
) -> tuple[list[ParsedLog], list[Rejected]] | Rejected:
    """The ``flake_runs`` runs of state ``state`` on ``tree``: the reports that could be
    read, and the rejections of its runs that reported no test case — or the first
    rejection of another kind, which stops the validation at once. A run that fails to
    collect rejects as ``collection_error``."""
    read: list[ParsedLog] = []
    reported_nothing: list[Rejected] = []
    for number in range(1, flake_runs + 1):
        parsed = _run_parsed(
            runner, image_digest, tree, test_cmd, timeout, state, number, parser, runs, report_path
        )
        if isinstance(parsed, Rejected):
            if parsed.code != BUILD_FAILURE:
                return parsed
            # One run may have reported nothing by chance: the state's other runs decide.
            reported_nothing.append(parsed)
            continue
        if parsed.collection_errors:
            failed = ", ".join(sorted(parsed.collection_errors))
            return _blamed(
                runs, Rejected(collection_error, state, f"collection failed for: {failed}")
            )
        read.append(parsed)
    return read, reported_nothing


def _validate(
    runner: TestRunner,
    *,
    image_digest: str,
    trees: Trees,
    test_cmd: Sequence[str],
    timeout: timedelta,
    flake_runs: int,
    flake_policy: str,
    parser: LogParser,
    report_path: str | None,
    build_failure_as_fail: bool,
    runs: list[RunLog],
) -> Validated | Rejected:
    """:func:`validate` on arguments already checked, keeping every run it makes in ``runs``."""

    # Step A is a smoke run: its exceptions and exit code reject, and its log is read only
    # for a test excused by a build failure. Asked for that, the base run's report comes
    # from the file the other runs read theirs from, and a run that left none built nothing.
    first = _kept_run(
        runner,
        image_digest,
        trees.base,
        test_cmd,
        timeout,
        "A",
        1,
        runs,
        report_path if build_failure_as_fail else None,
    )
    if isinstance(first, Rejected):
        return first

    state = _state_runs(
        runner,
        image_digest,
        trees.with_tests,
        test_cmd,
        timeout,
        "B",
        flake_runs=flake_runs,
        parser=parser,
        runs=runs,
        report_path=report_path,
        collection_error="tests_reference_new_symbols",
    )
    if isinstance(state, Rejected):
        return state
    before, reported_nothing = state
    failure = _state_failure("B", before, reported_nothing, runs, not build_failure_as_fail)
    if failure is not None:
        return failure

    state = _state_runs(
        runner,
        image_digest,
        trees.with_fix,
        test_cmd,
        timeout,
        "C",
        flake_runs=flake_runs,
        parser=parser,
        runs=runs,
        report_path=report_path,
        collection_error="unstable_test_ids",
    )
    if isinstance(state, Rejected):
        return state
    after, reported_nothing = state
    failure = _state_failure("C", after, reported_nothing, runs, not build_failure_as_fail)
    if failure is not None:
        return failure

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

    reports = (*before, *after)
    # A build-failure marker is no test. Asked to, the comparison leaves the B runs'
    # markers out; unasked, they are ids like any other, which C never reports.
    markers = [_build_markers(entry) for entry in before] if build_failure_as_fail else ()
    keyed: list[dict[str, TestStatus]] = [
        {
            normalize_test_id(test_id): status
            for test_id, status in entry.statuses.items()
            if not (index < len(markers) and test_id in markers[index])
        }
        for index, entry in enumerate(reports)
    ]
    # The published spelling of a test is the first C run's; a key no C run has
    # keeps the spelling of the first run that reported it at all.
    stored: Mapping[str, str] = {**_first_spellings(reports), **_first_spellings(after)}

    # Two spellings of one test inside a single run fold onto each other: a collision.
    for entry in reports:
        folded = {normalize_test_id(test_id) for test_id in entry.statuses}
        if len(folded) != len(entry.statuses):
            return Rejected("unstable_test_ids", "compare", "case_collision")

    # An id one run itself reported twice with two different outcomes is a flake
    # wherever it happens: flaky under its stored spelling, in no other list.
    disputed = {normalize_test_id(test_id) for entry in reports for test_id in entry.disputed}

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
            base_report = parser.parse(first[1])
        except UnparseableLog as error:
            return Rejected("unparseable_log", "A", str(error))
        at_base = {
            normalize_test_id(test_id): status for test_id, status in base_report.statuses.items()
        }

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
