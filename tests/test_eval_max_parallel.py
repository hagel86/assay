"""How many trials run at once on the Docker backend: the number the config writes is the number
that run, with no ceiling above it; and the docs say so where a reader looks for it.

On the OpenShell backend a run is held to ``sandbox.openshell.max_parallel``, with a note
(``test_eval_run.py``).
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_eval_config import _minimal_doc
from test_eval_run import _adapter_factory, _pass_log, _seed_env, _Together

from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import run_eval
from assay.testing.fake_testrunner import FakeTestRunner

_ROOT = Path(__file__).parent.parent


def test_on_the_docker_backend_as_many_trials_run_at_once_as_the_config_says(
    tmp_path: Path,
) -> None:
    # Three is neither clamped to two nor held to the gateway's limit: the number written is
    # the number that run. Three tasks and two arms are six trials, and each waits in its
    # sandbox until three run together, so nothing comes of it unless three really do.
    cfg, trees = _seed_env(tmp_path, n_tasks=3)
    three = replace(
        cfg,
        max_parallel=3,
        sandbox=replace(cfg.sandbox, openshell=replace(cfg.sandbox.openshell, max_parallel=1)),
    )
    together = _Together(at_once=3)

    out = run_eval(
        three,
        epochs=1,
        workers=three.max_parallel,  # what the command passes
        adapter_factory=_adapter_factory(6),
        sandbox=together,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(6)])),
    )

    assert out.exit_code == 0, out.message
    assert together.most_at_once == 3


@pytest.mark.parametrize("written", [1, 2, 3, 30])
def test_the_parser_takes_the_number_written_however_large(written: int) -> None:
    assert parse_eval_config(_minimal_doc(max_parallel=written)).max_parallel == written


@pytest.mark.parametrize("written", [-1, 1.5, "3", True, None])
def test_the_parser_refuses_what_is_no_count_of_trials(written: Any) -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(max_parallel=written))

    assert any("max_parallel" in problem for problem in refused.value.problems)


def _section_4_9() -> str:
    spec = (_ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8")
    (section,) = re.findall(
        r"\*\*4\.9 How many trials run at once\.\*\*(.*?)(?=\n\n\*\*|\n\n## |$)",
        spec,
        flags=re.DOTALL,
    )
    return str(section)


def test_the_spec_states_what_the_docker_backend_does_with_the_number() -> None:
    # The rule in one place, where the Docker backend is described: what a written number is
    # worth, that nothing is clamped, and what a config that says nothing gets.
    section = _section_4_9()

    for said in (
        "`max_parallel` is the number of trials that run at once",
        "any integer of 1 or more",
        "clamps nothing",
        "`sandbox.cpus`",
        "`sandbox.memory_mb`",
        "one at least",
    ):
        assert said in section, said


def test_the_backends_table_sends_the_reader_to_the_rule() -> None:
    spec = (_ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8")
    (row,) = [line for line in spec.splitlines() if line.startswith("| At once |")]
    docker = row.split("|")[2]

    assert "`max_parallel`" in docker and "(4.9)" in docker
    assert not re.search(r"clamped to `?2", row, flags=re.IGNORECASE)


def test_the_readme_says_how_many_trials_run_at_once() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    _, section = readme.split("## Evaluating agents", 1)
    section = section.split("\n## ", 1)[0]

    assert "Trials run `max_parallel` at once." in section
    assert "clamps nothing" in section
    # The SPEC's rule, in the README's words: a resume is refused, not held to the old number.
    assert "A resume with another number than the run started with is refused" in section
