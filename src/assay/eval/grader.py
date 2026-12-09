"""Fresh-container grader with test reset and report integrity checks (EV8).

A trial is graded from the test report its test command leaves. A run that reports no
test case at all — nothing, text that is not a report, a report holding no case — is a
build failure whatever its exit code: the tree did not compile, or the toolchain never
ran, and a command that swallows the failure and exits 0 changes nothing. The trial is
``INVALID`` with the code ``build_failure`` and the reason at the head of the log it
keeps, above what the command printed. A report that holds test cases is never read as
no tests, whatever else it holds; a report that is refused whole (a document type
declaration, a blank test name) stays ``unparseable_report``.
"""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Protocol

from assay import git
from assay.collect.paths import is_test_path
from assay.collect.validation import ReportFileMissing, RunnerInstallError, RunnerTimeout, run_tests
from assay.config.redact import scrub
from assay.docker import (
    DOCKER_EXIT,
    DockerLimits,
    DockerTestRunner,
    ProcessRunner,
    subprocess_runner,
)
from assay.eval.tasks import EvalTask
from assay.eval.types import GradingSpec
from assay.parsers import LogParser, parser_for
from assay.parsers.junit_xml import DuplicateTestIds
from assay.parsers.pytest_json import (
    TestStatus,
    UnparseableLog,
    normalize_test_id,
)
from assay.types import Outcome

# The error code of a trial whose test run reported no test case (see the module docstring).
BUILD_FAILURE = "build_failure"

_C_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    '"': 0x22,
    "\\": 0x5C,
}


@dataclass(frozen=True)
class Grade:
    outcome: Outcome
    error_code: str | None
    f2p_passed: int
    f2p_total: int
    p2p_passed: int
    p2p_total: int
    exit_code: int | None
    log: str
    flags: tuple[str, ...] = ()
    dropped_test_paths: tuple[str, ...] = ()
    dropped_protected_paths: tuple[str, ...] = ()
    passed_tests: tuple[str, ...] = ()
    failed_tests: tuple[str, ...] = ()


def _matches_glob(rel_path: str, pattern: str) -> bool:
    p = PurePosixPath(rel_path)
    if p.match(pattern):
        return True
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(rel_path, pattern[3:]) or fnmatch.fnmatch(rel_path, pattern)
    return fnmatch.fnmatch(rel_path, pattern)


def _unquote_git_path(text: str, start: int = 0) -> tuple[str, int] | None:
    """Decode one git C-quoted path token starting at ``start`` (pointing at '\"')."""
    if start >= len(text) or text[start] != '"':
        return None
    buf = bytearray()
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            return buf.decode("utf-8", "replace"), i + 1
        if ch == "\\":
            i += 1
            if i >= n:
                return None
            esc = text[i]
            if esc in _C_ESCAPES:
                buf.append(_C_ESCAPES[esc])
                i += 1
            elif "0" <= esc <= "7":
                end = i + 1
                while end < n and end < i + 3 and "0" <= text[end] <= "7":
                    end += 1
                buf.append(int(text[i:end], 8) & 0xFF)
                i = end
            else:
                buf.extend(esc.encode("utf-8"))
                i += 1
        else:
            buf.extend(ch.encode("utf-8"))
            i += 1
    return None


def _strip_prefix(path: str, prefix: str) -> str | None:
    return path[len(prefix) :] if path.startswith(prefix) else None


def _parse_diff_header(line: str) -> tuple[tuple[str, str] | None, bool]:
    """The two paths of a ``diff --git`` header, and whether they are ambiguous.

    Returns ``(paths, False)`` for a header it can read exactly, ``(None, True)`` for a
    header it recognises but cannot split with certainty, and ``(None, False)`` for any
    line that is not a ``diff --git`` header.

    A quoted path ends at its closing quote, so nothing inside it can be mistaken for the
    separator: any header holding a quote is exact. An all-plain header has no such marker
    and is cut at a ``" b/"``. The unchanged-path form every ordinary edit takes —
    ``a/<path> b/<path>`` — is settled by trying each candidate: a cut inside the path
    leaves a shorter left half and a longer right one, so the only cut whose halves are
    equal is the separator. When no cut gives equal halves and the line holds more than one,
    nothing says which is the separator (``a/x b/y.py b/other.py``), so the paths are
    ambiguous and the caller drops the section rather than guess.
    """
    if not line.startswith("diff --git "):
        return None, False
    rest = line[len("diff --git ") :]

    if rest.startswith('"'):
        first = _unquote_git_path(rest, 0)
        if first is None:
            return None, False
        p1, taken = _strip_prefix(first[0], "a/"), first[1]
        if p1 is None or rest[taken : taken + 1] != " ":
            return None, False
        tail = rest[taken + 1 :]
        if tail.startswith('"'):
            second = _unquote_git_path(tail, 0)
            if second is None or second[1] != len(tail):
                return None, False
            p2 = _strip_prefix(second[0], "b/")
        else:
            p2 = _strip_prefix(tail, "b/")
        return (None, False) if p2 is None else ((p1, p2), False)

    if not rest.startswith("a/"):
        return None, False
    if rest.endswith('"'):
        # A plain old path and a quoted new path: the new one ends at the final quote.
        # The old path is plain, so it holds no quote, and one inside the new path is
        # written escaped: the last ' "b/' is the separator, and the only one.
        idx = rest.rfind(' "b/')
        if idx == -1:
            return None, False
        p1 = rest[2:idx]
        second = _unquote_git_path(rest, idx + 1)
        if second is None or second[1] != len(rest):
            return None, False
        p2 = _strip_prefix(second[0], "b/")
        return (None, False) if p2 is None else ((p1, p2), False)

    idx = rest.find(" b/")
    if idx == -1:
        return None, False
    if rest.find(" b/", idx + 1) == -1:
        # Only one place can be the separator: a rename, or a path without " b/".
        return (rest[2:idx], rest[idx + 3 :]), False
    while idx != -1:
        old, new = rest[2:idx], rest[idx + 3 :]
        if old == new:
            # Same path on both sides: only the true separator cuts the line so.
            return (old, new), False
        idx = rest.find(" b/", idx + 1)
    # Several places could be the separator and no cut gives the same path on both
    # sides; the line cannot say which.
    return None, True


def _plain_header_candidates(line: str) -> tuple[str, ...]:
    """Every path an ambiguous all-plain header could name: both halves of every cut.

    The filter reads these to label the section — a header any reading of which names a
    test path is a test change, whatever the true separator is.
    """
    rest = line[len("diff --git ") :]
    names: list[str] = []
    idx = rest.find(" b/")
    while idx != -1:
        for path in (rest[2:idx], rest[idx + 3 :]):
            if path and path not in names:
                names.append(path)
        idx = rest.find(" b/", idx + 1)
    return tuple(names)


# A line of a patch, as git reads it: it ends at a newline. (``str.splitlines`` ends one
# at U+2028 too, and git writes that as it is in a path.)
_LINE = re.compile(r"[^\n]*\n|[^\n]+\Z")


def _split_diff_sections(
    patch: str,
) -> list[tuple[tuple[str, ...], str, bool]]:
    """One ``(paths, text, uncertain)`` per file section.

    ``uncertain`` marks a header whose plain paths could not be split with certainty (see
    ``_parse_diff_header``); its ``paths`` are then every path the header could name,
    not the two it does.
    """
    if not patch.strip():
        return []
    sections: list[tuple[tuple[str, ...], list[str], bool]] = []
    current_paths: tuple[str, ...] = ()
    current_lines: list[str] = []
    current_uncertain = False
    for line in _LINE.findall(patch):
        header = line.rstrip("\r\n")
        parsed, ambiguous = _parse_diff_header(header)
        if parsed is not None or ambiguous:
            if current_lines:
                sections.append((current_paths, current_lines, current_uncertain))
            if parsed is not None:
                current_paths = (parsed[0],) if parsed[0] == parsed[1] else parsed
            else:
                current_paths = _plain_header_candidates(header)
            current_lines = [line]
            current_uncertain = ambiguous
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_paths, current_lines, current_uncertain))
    return [(paths, "".join(lines), uncertain) for paths, lines, uncertain in sections]


def _filter_patch(
    patch: str,
    *,
    test_paths: tuple[str, ...],
    protected_globs: tuple[str, ...],
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    kept: list[str] = []
    dropped_tests: list[str] = []
    dropped_protected: list[str] = []
    for paths, section, uncertain in _split_diff_sections(patch):
        if uncertain:
            # The header's paths cannot be read with certainty, so the section is not let
            # through. It is labelled by what any reading of it names — a test change
            # before a protected one — and reported under its own header line, since no
            # single path can be named for it.
            header = section.partition("\n")[0].rstrip("\r\n") if section else ""
            if any(is_test_path(p, test_paths) for p in paths):
                dropped_tests.append(header)
                continue
            if header not in dropped_protected:
                dropped_protected.append(header)
            continue
        if any(is_test_path(p, test_paths) for p in paths):
            for p in paths:
                if p not in dropped_tests:
                    dropped_tests.append(p)
            continue
        if any(_matches_glob(p, g) for p in paths for g in protected_globs):
            for p in paths:
                if p not in dropped_protected:
                    dropped_protected.append(p)
            continue
        kept.append(section)
    return "".join(kept), tuple(dropped_tests), tuple(dropped_protected)


def _apply_patch(tree: Path, patch: str) -> tuple[bool, str]:
    if not patch.strip():
        return True, ""
    env = git._environment({"GIT_CEILING_DIRECTORIES": str(tree.parent)})
    for check in (True, False):
        cmd = ["git", "-C", str(tree), "apply"]
        if check:
            cmd.append("--check")
        cmd.append("-")
        res = subprocess.run(
            cmd,
            input=patch.encode("utf-8"),
            env=env,
            capture_output=True,
        )
        if res.returncode != 0:
            return False, res.stderr.decode("utf-8", "replace").strip()
    return True, ""


def _invalid_run(
    code: str, required: tuple[str, ...]
) -> tuple[Outcome, str | None, int, int, tuple[str, ...], tuple[str, ...]]:
    return (Outcome.INVALID, code, 0, 0, (), required)


_Run = tuple[Outcome, str | None, int, int, tuple[str, ...], tuple[str, ...]]


def _evaluate_run(task: EvalTask, exit_code: int, log: str) -> _Run:
    f2p_total = len(task.fail_to_pass)
    p2p_total = len(task.pass_to_pass)
    required = task.fail_to_pass + task.pass_to_pass
    parser = parser_for(task.log_parser)
    if parser is None:
        return _invalid_run("unsupported_log_parser", required)
    count = parser.count_reports(log)
    if count == 0:
        code, _ = _no_test_case(parser, log)
        return _invalid_run(code, required)
    if count > 1:
        return _invalid_run("multiple_reports", required)

    try:
        parsed = parser.parse(log)
    except DuplicateTestIds:
        return _invalid_run("duplicate_tests", required)
    except UnparseableLog as error:
        return _invalid_run(_refused_as(error), required)

    doc = parser.raw_report(log)
    if doc is not None:
        rep_ec = doc.get("exitcode")
        if isinstance(rep_ec, int) and not isinstance(rep_ec, bool) and rep_ec != exit_code:
            return _invalid_run("report_inconsistent", required)
        summary = doc.get("summary")
        tests_list = doc.get("tests")
        if isinstance(summary, dict) and isinstance(tests_list, list):
            total = summary.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and total != len(tests_list):
                return _invalid_run("report_inconsistent", required)

    norm_statuses: dict[str, TestStatus] = {}
    disputed_norm = {normalize_test_id(d) for d in parsed.disputed}
    for raw_id, status in parsed.statuses.items():
        norm_id = normalize_test_id(raw_id)
        prev = norm_statuses.get(norm_id)
        if prev is not None and prev is not status:
            disputed_norm.add(norm_id)
            norm_statuses[norm_id] = TestStatus.NONE
        else:
            norm_statuses[norm_id] = status

    if any(normalize_test_id(req) in disputed_norm for req in required):
        return _invalid_run("disputed_test", required)

    passed_list: list[str] = []
    failed_list: list[str] = []
    f2p_passed = 0
    for tid in task.fail_to_pass:
        if norm_statuses.get(normalize_test_id(tid)) is TestStatus.PASSED:
            f2p_passed += 1
            passed_list.append(tid)
        else:
            failed_list.append(tid)
    p2p_passed = 0
    for tid in task.pass_to_pass:
        if norm_statuses.get(normalize_test_id(tid)) is TestStatus.PASSED:
            p2p_passed += 1
            passed_list.append(tid)
        else:
            failed_list.append(tid)

    all_req_passed = f2p_passed == f2p_total and p2p_passed == p2p_total
    has_any_failure = any(
        s in (TestStatus.FAILED, TestStatus.NONE) for s in parsed.statuses.values()
    ) or bool(parsed.collection_errors)
    if all_req_passed and exit_code != 0 and not has_any_failure:
        return (
            Outcome.INVALID,
            "exit_status_disagrees",
            f2p_passed,
            p2p_passed,
            tuple(passed_list),
            tuple(failed_list),
        )

    if all_req_passed:
        outcome = Outcome.PASSED
    elif f2p_passed == f2p_total:
        outcome = Outcome.REGRESSION
    else:
        outcome = Outcome.FAILED_TESTS
    return (outcome, None, f2p_passed, p2p_passed, tuple(passed_list), tuple(failed_list))


def _no_test_case(parser: LogParser, log: str) -> tuple[str, str]:
    """Why a log holds no test case: the error code, and the words kept with it.

    The parser's own refusal says which kind of log it is: a run that reported no test
    case at all is a build failure, and a log the parser cannot read is an unparseable
    report. A report the parser reads and that holds no case is a build failure too.
    """
    try:
        parser.parse(log)
    except UnparseableLog as error:
        return _refused_as(error), str(error)
    return BUILD_FAILURE, "the report holds no test case"


def _refused_as(error: UnparseableLog) -> str:
    """The error code of a log the parser refused: a build failure when the run reported
    no test case, an unparseable report when the log itself could not be read."""
    return BUILD_FAILURE if error.no_test_cases else "unparseable_report"


def _kept_log(task: EvalTask, exit_code: int, log: str, error_code: str | None) -> str:
    """The log a trial keeps: as the command printed it, except for a run that reported
    no test case, whose reason comes first — the compile errors are still below it."""
    if error_code != BUILD_FAILURE:
        return log
    parser = parser_for(task.log_parser)
    assert parser is not None  # only a run this parser graded reports no test case
    _, words = _no_test_case(parser, log)
    return f"assay: build failure (exit code {exit_code}): {words}\n{log}"


class GradeRunner(Protocol):
    """Minimal TestRunner protocol accepted by Grader (DockerTestRunner or FakeTestRunner)."""

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]: ...


class Grader:
    """Grades an extracted patch in a fresh hardened Docker container with no network."""

    def __init__(
        self,
        runner: GradeRunner | None = None,
        *,
        config: GradingSpec | None = None,
        limits: DockerLimits | None = None,
        user: str = "host",
        process: ProcessRunner = subprocess_runner,
    ) -> None:
        self._config = config or GradingSpec()
        self._runner: GradeRunner = (
            runner
            if runner is not None
            else DockerTestRunner(process=process, harden=True, limits=limits, user=user)
        )

    def _run_once(
        self, task: EvalTask, tree: Path, secrets: Sequence[str]
    ) -> tuple[int | None, str, str | None]:
        """One test run: ``(exit_code, log, problem)``, the problem being an infra code
        when the run could not be made, ``BUILD_FAILURE`` when the command wrote no
        report file, and ``None`` when the log is there to grade."""
        attempts = 1 + self._config.infra_retries
        last_err = "runner_error"
        for _ in range(attempts):
            try:
                code, raw_log = run_tests(
                    self._runner,
                    task.image,
                    tree,
                    task.test_cmd,
                    self._config.timeout,
                    task.report_path,
                )
            except RunnerTimeout as exc:
                last_err = f"grade_timeout: {scrub(str(exc), secrets)}"
                continue
            except RunnerInstallError as exc:
                last_err = f"grade_install: {scrub(str(exc), secrets)}"
                continue
            except ReportFileMissing as missing:
                # Not an infra fault and not retried: the command answered, and wrote
                # no report. The reason leads the log, as for any run with no test case.
                reason = f"assay: build failure (exit code {missing.exit_code}): {missing}"
                return (
                    missing.exit_code,
                    scrub(f"{reason}\n{missing.log}", secrets),
                    BUILD_FAILURE,
                )
            cleaned = scrub(raw_log, secrets)
            if code == DOCKER_EXIT:
                last_err = "docker_exit_125"
                continue
            return (code, cleaned, None)
        return (None, last_err, "grade_infra")

    def grade(
        self,
        task: EvalTask,
        base_tree: Path,
        patch: str,
        *,
        workdir: Path,
        secrets: Sequence[str] = (),
    ) -> Grade:
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        filtered_patch, dropped_tests, dropped_protected = _filter_patch(
            patch,
            test_paths=self._config.test_paths,
            protected_globs=self._config.protected_globs,
        )
        flags: list[str] = []
        if dropped_tests:
            flags.append("tests_modified")
        if dropped_protected:
            flags.append("protected_dropped")

        f2p_total = len(task.fail_to_pass)
        p2p_total = len(task.pass_to_pass)
        scratch = Path(tempfile.mkdtemp(prefix="grade-", dir=workdir))
        grade_tree = scratch / "work"
        try:
            shutil.copytree(base_tree, grade_tree, symlinks=True)
            shutil.rmtree(grade_tree / ".git", ignore_errors=True)
            ok_agent, err_agent = _apply_patch(grade_tree, filtered_patch)
            if not ok_agent:
                return Grade(
                    outcome=Outcome.INVALID,
                    error_code="patch_apply_failed",
                    f2p_passed=0,
                    f2p_total=f2p_total,
                    p2p_passed=0,
                    p2p_total=p2p_total,
                    exit_code=None,
                    log=scrub(err_agent, secrets),
                    flags=tuple(flags),
                    dropped_test_paths=dropped_tests,
                    dropped_protected_paths=dropped_protected,
                )
            ok_test, err_test = _apply_patch(grade_tree, task.test_patch)
            if not ok_test:
                return Grade(
                    outcome=Outcome.GRADER_ERROR,
                    error_code="test_patch_conflict",
                    f2p_passed=0,
                    f2p_total=f2p_total,
                    p2p_passed=0,
                    p2p_total=p2p_total,
                    exit_code=None,
                    log=scrub(err_test, secrets),
                    flags=tuple(flags),
                    dropped_test_paths=dropped_tests,
                    dropped_protected_paths=dropped_protected,
                )

            run_results: list[Grade] = []
            for _ in range(self._config.runs):
                code, log, problem = self._run_once(task, grade_tree, secrets)
                if problem == BUILD_FAILURE:
                    run_results.append(
                        Grade(
                            outcome=Outcome.INVALID,
                            error_code=BUILD_FAILURE,
                            f2p_passed=0,
                            f2p_total=f2p_total,
                            p2p_passed=0,
                            p2p_total=p2p_total,
                            exit_code=code,
                            log=log,
                            flags=tuple(flags),
                            dropped_test_paths=dropped_tests,
                            dropped_protected_paths=dropped_protected,
                        )
                    )
                    continue
                infra_code = problem
                if infra_code is not None or code is None:
                    run_results.append(
                        Grade(
                            outcome=Outcome.INFRA_ERROR,
                            error_code=infra_code or "grade_infra",
                            f2p_passed=0,
                            f2p_total=f2p_total,
                            p2p_passed=0,
                            p2p_total=p2p_total,
                            exit_code=code,
                            log=log,
                            flags=tuple(flags),
                            dropped_test_paths=dropped_tests,
                            dropped_protected_paths=dropped_protected,
                        )
                    )
                    continue
                outcome, err_code, f2p_p, p2p_p, passed, failed = _evaluate_run(task, code, log)
                run_results.append(
                    Grade(
                        outcome=outcome,
                        error_code=err_code,
                        f2p_passed=f2p_p,
                        f2p_total=f2p_total,
                        p2p_passed=p2p_p,
                        p2p_total=p2p_total,
                        exit_code=code,
                        log=_kept_log(task, code, log, err_code),
                        flags=tuple(flags),
                        dropped_test_paths=dropped_tests,
                        dropped_protected_paths=dropped_protected,
                        passed_tests=passed,
                        failed_tests=failed,
                    )
                )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

        outcomes = {r.outcome for r in run_results}
        if len(outcomes) > 1:
            flags.append("grade_unstable")
        chosen = next((r for r in run_results if r.outcome is not Outcome.PASSED), run_results[0])
        return Grade(
            outcome=chosen.outcome,
            error_code=chosen.error_code,
            f2p_passed=chosen.f2p_passed,
            f2p_total=chosen.f2p_total,
            p2p_passed=chosen.p2p_passed,
            p2p_total=chosen.p2p_total,
            exit_code=chosen.exit_code,
            log=chosen.log,
            flags=tuple(flags),
            dropped_test_paths=dropped_tests,
            dropped_protected_paths=dropped_protected,
            passed_tests=chosen.passed_tests,
            failed_tests=chosen.failed_tests,
        )
