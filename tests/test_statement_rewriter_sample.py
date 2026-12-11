"""The sample rewriter in ``examples/``: it gives the model command a prompt carrying the
pull request, its language and its tests, and prints what the command prints.

``cat`` stands in for the model in these tests: it answers with the prompt it was given, so
the prompt is what the assertions read.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from assay.catalog.records import StatementRewriter
from assay.collect.statement import rewrite_statement

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "statement_rewriter.py"
COMMAND = [sys.executable, str(SAMPLE)]
MODEL_COMMAND = "ASSAY_REWRITER_MODEL_COMMAND"
GIVEN = {
    "pr_title": "Add a limiter",
    "pr_body": "It caps a burst.",
    "test_patch": "+def test_over_the_limit(): ...\n",
    "language": "go",
}
HERE = b"examples/statement_rewriter.py: "
FIRST_LINE = "You rewrite a merged pull request's description into the problem statement of a"


def run(
    arguments: list[str], model_command: str | None, given: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    """Run the sample with ``model_command`` as its model command, on ``given``."""
    env = dict(os.environ)
    env.pop(MODEL_COMMAND, None)
    if model_command is not None:
        env[MODEL_COMMAND] = model_command
    return subprocess.run(
        [*COMMAND, *arguments], input=given, capture_output=True, env=env, check=False
    )


def test_the_sample_prints_the_model_s_answer_to_a_prompt_naming_the_pull_and_its_tests() -> None:
    done = run([], "cat", json.dumps(GIVEN).encode("utf-8"))

    assert (done.returncode, done.stderr) == (0, b"")
    prompt = done.stdout.decode("utf-8")
    for part in GIVEN.values():
        assert part in prompt
    assert "Name the public API the tests call: types, fields, function signatures." in prompt
    assert "Do not describe the implementation" in prompt


def test_a_language_the_source_did_not_name_is_asked_of_as_unknown() -> None:
    given = {**GIVEN, "language": None}

    prompt = run([], "cat", json.dumps(given).encode("utf-8")).stdout.decode("utf-8")

    assert "Repository language:\nunknown\n" in prompt


def test_the_sample_serves_as_a_source_s_rewriter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MODEL_COMMAND, "cat")

    text, rewriter = rewrite_statement(
        COMMAND,
        title=GIVEN["pr_title"],
        body=GIVEN["pr_body"],
        test_patch=GIVEN["test_patch"],
        language=GIVEN["language"],
    )

    assert text.splitlines()[0] == FIRST_LINE
    assert GIVEN["test_patch"].strip() in text
    assert rewriter == StatementRewriter(
        " ".join(COMMAND), "assay-statement-rewriter 1.0.0; model command: cat"
    )


def test_the_sample_names_its_version_and_the_model_command() -> None:
    named = run(["--version"], "llm -m small")
    unset = run(["--version"], None)

    assert named.stdout == b"assay-statement-rewriter 1.0.0; model command: llm -m small\n"
    assert unset.stdout == b"assay-statement-rewriter 1.0.0; model command: unset\n"


def test_the_sample_refuses_to_run_without_a_model_command() -> None:
    done = run([], None, b"{}")

    assert (done.returncode, done.stdout, done.stderr) == (
        2,
        b"",
        HERE + b"ASSAY_REWRITER_MODEL_COMMAND is not set\n",
    )


def test_the_sample_refuses_input_that_is_not_what_a_rewriter_is_given() -> None:
    not_json = run([], "cat", b"not json")
    incomplete = [run([], "cat", given) for given in (b"[]", b"{}", b'{"pr_title": "Add"}')]

    assert (not_json.returncode, not_json.stderr) == (2, HERE + b"the input is not JSON\n")
    assert all((done.returncode, done.stdout) == (2, b"") for done in incomplete), incomplete
    assert incomplete[1].stderr == (
        HERE + b"the input is not an object with pr_title, pr_body, test_patch and language\n"
    )


def test_a_failing_or_a_silent_model_command_is_no_rewrite() -> None:
    failing = run([], "echo 'no quota' >&2; exit 3", json.dumps(GIVEN).encode("utf-8"))
    silent = run([], "true", json.dumps(GIVEN).encode("utf-8"))

    assert (failing.returncode, failing.stdout, failing.stderr) == (3, b"", b"no quota\n")
    assert (silent.returncode, silent.stdout, silent.stderr) == (
        1,
        b"",
        HERE + b"the model command printed nothing\n",
    )
