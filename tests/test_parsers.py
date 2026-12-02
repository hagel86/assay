"""The ``pytest_json`` parser: a recorded ``--json-report`` log to a status per test."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from assay.parsers.pytest_json import (
    TestStatus,
    UnparseableLog,
    normalize_test_id,
    parse,
)

LOGS = Path(__file__).parent / "fixtures" / "logs"
P, F, S, N = TestStatus.PASSED, TestStatus.FAILED, TestStatus.SKIPPED, TestStatus.NONE


def report(*tests: tuple[str, str], collectors: tuple[tuple[str, str], ...] = ()) -> str:
    """A minimal report document: the fields the parser reads."""
    return json.dumps(
        {
            "tests": [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in tests],
            "collectors": [{"nodeid": nodeid, "outcome": o} for nodeid, o in collectors],
        }
    )


def raised(call: Callable[[], object], kind: type[Exception]) -> Exception:
    """The exception ``call`` raises, so a missing raise is an assertion failure, not a crash."""
    try:
        call()
    except Exception as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


def test_a_recorded_report_maps_passed_failed_skipped_and_error() -> None:
    parsed = parse((LOGS / "pytest_mixed.log").read_text())

    assert dict(parsed.statuses) == {
        "tests/test_x.py::test_passes": P,
        "tests/test_x.py::test_fails": F,
        "tests/test_x.py::test_skipped": S,
        "tests/test_x.py::test_setup_error": N,
        "tests/test_x.py::test_xfails": N,
        "tests/test_x.py::test_xpasses": N,
        "tests/test_x.py::test_param[1]": P,
        "tests/test_x.py::test_param[2]": P,
    }
    assert parsed.collection_errors == ()


def test_an_outcome_the_parser_does_not_know_is_none() -> None:
    parsed = parse(report(("a.py::t", "weird")))

    assert dict(parsed.statuses) == {"a.py::t": N}


def test_ids_are_stored_as_reported_and_the_comparison_key_folds_case_and_trims() -> None:
    parsed = parse(report(("  Tests/Test_X.py::test_y \n", "passed")))

    assert dict(parsed.statuses) == {"  Tests/Test_X.py::test_y \n": P}
    assert normalize_test_id("Tests/Test_X.py::test_y") == normalize_test_id(
        "tests/test_x.py::test_y"
    )
    assert normalize_test_id("  Tests/Test_X.py::test_y \n") == "tests/test_x.py::test_y"


def test_a_class_segment_is_not_dropped_from_an_id() -> None:
    with_class = normalize_test_id("Tests/Test_X.py::Test_Y::test_y")

    assert with_class == "tests/test_x.py::test_y::test_y"
    assert with_class != normalize_test_id("tests/test_x.py::test_y")


def test_a_non_ascii_id_is_case_folded_the_unicode_way() -> None:
    assert normalize_test_id("tests/test_stra\u00dfe.py::T") == "tests/test_strasse.py::t"


def test_ids_that_fold_together_are_kept_apart_each_with_its_own_status() -> None:
    parsed = parse(report(("A.py::t", "passed"), ("a.py::T", "failed")))

    assert dict(parsed.statuses) == {"A.py::t": P, "a.py::T": F}


def test_the_same_id_twice_keeps_an_agreed_status_and_loses_a_disputed_one() -> None:
    same = parse(report(("a.py::t", "passed"), ("a.py::t", "passed")))
    disputed = parse(report(("a.py::t", "passed"), ("a.py::t", "failed")))

    assert dict(same.statuses) == {"a.py::t": P}
    assert dict(disputed.statuses) == {"a.py::t": N}


def test_a_report_may_be_the_whole_log_or_indented_over_many_lines() -> None:
    document = report(("a.py::t", "failed"))

    assert dict(parse(document).statuses) == {"a.py::t": F}
    assert dict(parse(json.dumps(json.loads(document), indent=2)).statuses) == {"a.py::t": F}


def test_a_passed_line_printed_outside_the_json_gives_no_status() -> None:
    log = "PASSED tests/test_x.py::test_ghost\n" + (LOGS / "pytest_mixed.log").read_text()

    parsed = parse(log)

    assert "tests/test_x.py::test_ghost" not in parsed.statuses
    assert len(parsed.statuses) == 8


def test_a_log_with_only_a_passed_line_is_unparseable() -> None:
    raised(lambda: parse("PASSED x::y\n"), UnparseableLog)


@pytest.mark.parametrize(
    "log",
    [
        "",
        "   \n",
        "not json at all",
        "{not json",
        "[1, 2, 3]",
        '{"tests": "nope"}',
        '{"collectors": []}',
        report(),
        report(collectors=(("a.py", "passed"),)),
    ],
)
def test_an_empty_report_or_a_log_without_one_is_unparseable(log: str) -> None:
    raised(lambda: parse(log), UnparseableLog)


@pytest.mark.parametrize("nodeid", ["", " ", "\t\n"])
def test_a_test_entry_with_a_blank_id_makes_the_log_unparseable(nodeid: str) -> None:
    raised(lambda: parse(report((nodeid, "passed"))), UnparseableLog)


@pytest.mark.parametrize(
    "entry",
    [{"outcome": "passed"}, {"nodeid": "a.py::t"}, {"nodeid": 7, "outcome": "passed"}, "a.py::t"],
)
def test_a_test_entry_missing_its_id_or_outcome_makes_the_log_unparseable(entry: object) -> None:
    log = json.dumps({"tests": [entry]})

    raised(lambda: parse(log), UnparseableLog)


def test_lines_that_start_with_a_brace_but_are_not_the_report_are_skipped() -> None:
    log = "\n".join(
        [
            "{not json",
            '{"event": "start"}',
            report(("a.py::t", "passed")),
            "{trailing noise",
        ]
    )

    assert dict(parse(log).statuses) == {"a.py::t": P}


def test_the_last_report_in_a_log_is_the_one_read() -> None:
    log = report(("a.py::old", "passed")) + "\n" + report(("a.py::new", "failed"))

    assert dict(parse(log).statuses) == {"a.py::new": F}


def test_a_collection_error_is_reported_and_is_not_an_empty_report() -> None:
    parsed = parse((LOGS / "pytest_collection_error.log").read_text())

    assert dict(parsed.statuses) == {}
    assert parsed.collection_errors == ("tests/test_new.py",)


def test_only_a_failed_collector_is_a_collection_error() -> None:
    parsed = parse(
        report(
            ("a.py::t", "passed"),
            collectors=(("", "passed"), ("a.py", "passed"), ("b.py", "failed")),
        )
    )

    assert parsed.collection_errors == ("b.py",)


# --- skips caused by a failed import (pytest.importorskip) ---------------------------------

IMPORT_SKIP = "Skipped: could not import 'brand_new_module': No module named 'brand_new_module'"


def skip_report(
    tests: tuple[dict[str, object], ...] = (), collectors: tuple[dict[str, object], ...] = ()
) -> str:
    return json.dumps({"tests": list(tests), "collectors": list(collectors)})


def test_the_recorded_import_skips_name_the_skipped_module_and_the_skipped_test() -> None:
    parsed = parse((LOGS / "pytest_import_skips.log").read_text())

    assert parsed.import_skips == (
        "tests/test_body.py::test_body_importorskip",
        "tests/test_mod_skip.py",
    )
    assert parsed.collection_errors == ()
    assert dict(parsed.statuses) == {
        "tests/test_body.py::test_plain_skip": S,
        "tests/test_body.py::test_body_importorskip": S,
        "tests/test_body.py::test_fine": P,
    }


def test_import_errors_raised_while_a_test_runs_are_plain_failures_not_import_skips() -> None:
    parsed = parse((LOGS / "pytest_runtime_import_error.log").read_text())

    assert dict(parsed.statuses) == {
        "tests/test_runtime.py::test_body_import_error": F,
        "tests/test_runtime.py::test_body_attribute_error": F,
        "tests/test_runtime.py::test_fine": P,
    }
    assert parsed.import_skips == ()
    assert parsed.collection_errors == ()


def test_a_skipped_collector_is_an_import_skip_only_when_its_reason_is_an_import_failure() -> None:
    parsed = parse(
        skip_report(
            tests=({"nodeid": "a.py::t", "outcome": "passed"},),
            collectors=(
                {
                    "nodeid": "b.py",
                    "outcome": "skipped",
                    "longrepr": f"('b.py', 3, \"{IMPORT_SKIP}\")",
                },
                {
                    "nodeid": "c.py",
                    "outcome": "skipped",
                    "longrepr": "('c.py', 3, 'Skipped: no GPU')",
                },
                {"nodeid": "d.py", "outcome": "skipped"},
                {"nodeid": "e.py", "outcome": "passed", "longrepr": IMPORT_SKIP},
            ),
        )
    )

    assert parsed.import_skips == ("b.py",)
    assert parsed.collection_errors == ()


@pytest.mark.parametrize("phase", ["setup", "call"])
def test_a_skipped_test_is_an_import_skip_when_its_setup_or_call_reason_is_an_import_failure(
    phase: str,
) -> None:
    skipped: dict[str, object] = {
        "nodeid": "a.py::t",
        "outcome": "skipped",
        phase: {"longrepr": IMPORT_SKIP},
    }
    other: dict[str, object] = {
        "nodeid": "a.py::u",
        "outcome": "skipped",
        phase: {"longrepr": "Skipped: no GPU"},
    }
    bare: dict[str, object] = {"nodeid": "a.py::v", "outcome": "skipped"}
    passed: dict[str, object] = {
        "nodeid": "a.py::w",
        "outcome": "passed",
        phase: {"longrepr": IMPORT_SKIP},
    }

    parsed = parse(skip_report(tests=(skipped, other, bare, passed)))

    assert parsed.import_skips == ("a.py::t",)


def test_the_import_skips_are_sorted_and_keep_the_ids_as_reported() -> None:
    first: dict[str, object] = {
        "nodeid": "Z.py::t",
        "outcome": "skipped",
        "call": {"longrepr": IMPORT_SKIP},
    }
    second: dict[str, object] = {
        "nodeid": "A.py::t",
        "outcome": "skipped",
        "call": {"longrepr": IMPORT_SKIP},
    }

    assert parse(skip_report(tests=(first, second))).import_skips == ("A.py::t", "Z.py::t")


# --- collection errors: only failed collectors, ids untouched --------------------------------


def test_a_skipped_or_errored_collector_that_is_not_failed_is_not_a_collection_error() -> None:
    parsed = parse(
        report(
            ("a.py::t", "passed"),
            collectors=(
                ("s.py", "skipped"),
                ("x.py", "xfailed"),
                ("e.py", "error"),
                ("f.py", "failed"),
            ),
        )
    )

    assert parsed.collection_errors == ("f.py",)


def test_collection_errors_keep_each_collector_id_exactly_and_in_report_order() -> None:
    parsed = parse(
        report(
            ("a.py::t", "passed"),
            collectors=(
                ("Tests/Test_B.py", "failed"),
                ("tests/a.py", "failed"),
                (" X.py ", "failed"),
            ),
        )
    )

    assert parsed.collection_errors == ("Tests/Test_B.py", "tests/a.py", " X.py ")


def test_a_report_whose_only_content_is_an_import_skipped_module_is_not_empty() -> None:
    skipped_module: dict[str, object] = {
        "nodeid": "tests/test_mod_skip.py",
        "outcome": "skipped",
        "longrepr": f"('x.py', 3, \"{IMPORT_SKIP}\")",
    }

    parsed = parse(skip_report(collectors=(skipped_module,)))

    assert dict(parsed.statuses) == {}
    assert parsed.import_skips == ("tests/test_mod_skip.py",)
    assert parsed.collection_errors == ()


def test_a_report_with_only_an_ordinary_skipped_collector_is_still_empty() -> None:
    plain: dict[str, object] = {
        "nodeid": "x.py",
        "outcome": "skipped",
        "longrepr": "Skipped: no GPU",
    }

    raised(lambda: parse(skip_report(collectors=(plain,))), UnparseableLog)


# --- the same id reported twice in one run -------------------------------------------------


@pytest.mark.parametrize(
    ("entries", "disputed"),
    [
        ((("a.py::t", "passed"), ("a.py::t", "failed")), ("a.py::t",)),
        ((("a.py::t", "failed"), ("a.py::t", "passed")), ("a.py::t",)),
        ((("a.py::t", "passed"), ("a.py::t", "passed")), ()),
        ((("a.py::t", "passed"), ("a.py::t", "failed"), ("a.py::t", "passed")), ("a.py::t",)),
        (
            (
                ("b.py::u", "passed"),
                ("b.py::u", "skipped"),
                ("a.py::t", "passed"),
                ("a.py::t", "error"),
            ),
            ("a.py::t", "b.py::u"),
        ),
        ((("a.py::t", "passed"), ("a.py::T", "failed")), ()),
        ((("a.py::t", "passed"),), ()),
    ],
)
def test_ids_reported_twice_with_different_outcomes_are_listed_as_disputed(
    entries: tuple[tuple[str, str], ...], disputed: tuple[str, ...]
) -> None:
    assert parse(report(*entries)).disputed == disputed


def test_many_disputed_ids_are_listed_sorted_whatever_the_report_order() -> None:
    names = [f"m{n}.py::t" for n in (7, 3, 9, 1, 5, 8, 2, 6, 4, 0)]
    entries = [(name, outcome) for name in names for outcome in ("passed", "failed")]

    assert parse(report(*entries)).disputed == tuple(sorted(names))


def test_a_disputed_id_still_has_the_status_none() -> None:
    parsed = parse(report(("a.py::t", "passed"), ("a.py::t", "failed")))

    assert dict(parsed.statuses) == {"a.py::t": N}


# --- the import wording is the only signal of an import skip (probe I2) ----------------------


def test_a_plain_skip_that_uses_the_import_wording_is_read_as_an_import_skip() -> None:
    # The report does not say which exception raised the skip, so the wording is all there is.
    parsed = parse((LOGS / "pytest_plain_skip_wording.log").read_text())

    assert parsed.import_skips == (
        "tests/test_mod_wording.py",
        "tests/test_wording.py::test_plain_skip_with_import_wording",
    )
    assert dict(parsed.statuses) == {
        "tests/test_wording.py::test_plain_skip_with_import_wording": S,
        "tests/test_wording.py::test_fine": P,
    }


@pytest.mark.parametrize(
    "reason",
    [
        "('c.py', 3, 'Skipped: needs import of the data file')",
        "('c.py', 3, 'could not import without the wrapper')",
        "('c.py', 3, 'Skipped: import could not be done')",
        "import",
    ],
)
def test_a_skip_reason_that_only_mentions_an_import_is_not_an_import_skip(reason: str) -> None:
    entry = {"nodeid": "a.py::t", "outcome": "skipped", "call": {"longrepr": reason}}
    text = json.dumps({"tests": [entry, {"nodeid": "a.py::u", "outcome": "passed"}]})

    assert parse(text).import_skips == ()
