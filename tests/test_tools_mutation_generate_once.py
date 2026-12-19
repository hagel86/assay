"""What the mutation run's driver spends before any mutant runs. Its plan asks mutmut's
generator which mutants a changed file holds, once to learn which of its functions have any and
once again to count and name them per function; generating them is the slow step of a plan for a
large file, so a run asks for a file's mutants once, however many times it needs them."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import GitRepo
from test_tools_mutation import _ADD, _project

from tools import mutation

_FILE = "src/calc/calc.py"


class _Generator:
    """mutmut's generator as the driver asks for it: each call is kept by the file it was
    asked of, and answered as the real one would."""

    def __init__(self, real: object) -> None:
        self.real = real
        self.asked: list[str] = []

    def __call__(self, filename: str, *rest: object) -> object:
        self.asked.append(filename)
        return self.real(filename, *rest)  # type: ignore[operator]


@pytest.fixture
def generate(monkeypatch: pytest.MonkeyPatch) -> _Generator:
    """The generator as the driver asks for it in this process, with nothing kept from a test
    before: what the driver keeps is for one run, and each test is one."""
    import mutmut.mutation.file_mutation as where

    counted = _Generator(where.mutate_file_contents)
    monkeypatch.setattr(where, "mutate_file_contents", counted)
    mutation._generated.cache_clear()
    return counted


def _changed(git_repo: GitRepo) -> str:
    """Change the one function of ``calc.py``; the commit before is returned as the base."""
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit({_FILE: _ADD.replace("a + b", "b + a")})
    return base


def test_a_plan_asks_for_a_changed_file_s_mutants_once(
    git_repo: GitRepo, generate: _Generator
) -> None:
    _project(git_repo)
    base = _changed(git_repo)
    root = git_repo.path

    selected = mutation.changed_functions(root, base)
    count, parts = mutation.plan(root, [_FILE], selected)

    assert count == 1 and len(parts[0]) == 1 and parts[0][0].mutants > 0
    assert generate.asked == [_FILE]


def test_a_shard_s_cut_asks_for_nothing_more_than_the_plan_did(
    git_repo: GitRepo, generate: _Generator
) -> None:
    # A shard job makes the plan again before it cuts its part out, as the workflow has it.
    _project(git_repo)
    base = _changed(git_repo)
    root = git_repo.path

    selected = mutation.changed_functions(root, base)
    mutation.plan(root, [_FILE], selected)
    mine = mutation.cut(mutation.units_of(root, [_FILE], selected), 1)[0]

    assert [unit.function for unit in mine] == ["x_add"]
    assert generate.asked == [_FILE]


def test_two_changed_files_are_each_asked_for_once(git_repo: GitRepo, generate: _Generator) -> None:
    _project(git_repo)
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit(
        {
            _FILE: _ADD.replace("a + b", "b + a"),
            "src/calc/other.py": "def twice(x):\n    return x + x\n",
        }
    )
    root = git_repo.path
    files = sorted(mutation.changed_files(root, base))

    assert files == [_FILE, "src/calc/other.py"]
    mutation.plan(root, files, mutation.changed_functions(root, base))

    assert sorted(generate.asked) == files


def test_a_file_is_asked_for_again_once_its_content_changed(
    git_repo: GitRepo, generate: _Generator
) -> None:
    # What is kept is one answer for one content of a file: asked for the same file again,
    # nothing is generated; committed again, it is generated once more, and nothing of what it
    # held before is answered for it.
    _project(git_repo)
    base = _changed(git_repo)
    root = git_repo.path
    files = mutation.changed_files(root, base)
    assert mutation.plan(root, files, mutation.changed_functions(root, base))
    assert generate.asked == [_FILE]
    git_repo.commit({_FILE: _ADD.replace("a + b", "b * a")})

    count, parts = mutation.plan(root, files, mutation.changed_functions(root, base))

    assert generate.asked == [_FILE, _FILE]
    assert count == 1 and parts[0][0].names == ("calc.calc.x_add__mutmut_1",)
    assert Path(root, _FILE).read_text(encoding="utf-8").count("b * a") == 1


def test_the_plan_step_of_the_driver_names_the_change_whole_on_one_generation(
    git_repo: GitRepo,
    generate: _Generator,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # What the workflow's plan job runs: the shards as it names them, read off one generation.
    _project(git_repo)
    base = _changed(git_repo)
    monkeypatch.chdir(git_repo.path)

    code = mutation.main(["--base", base, "--functions", "--plan"])

    said = capsys.readouterr()
    assert code == 0, said.err
    assert "shards=1" in said.out and '"part":[1]' in said.out
    assert "1 mutants in 1 unit(s), on 1 shard(s)" in said.err
    assert "shard 1 of 1: 1 mutants: calc.calc.x_add" in said.err
    assert generate.asked == [_FILE]
