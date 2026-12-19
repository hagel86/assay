"""Mutation testing for a change: the source files it touched, or all of them.

    uv run python -m tools.mutation --base origin/main   # what a pull request changed, whole
    uv run python -m tools.mutation --base origin/main --functions   # what CI runs for a change
    uv run python -m tools.mutation --base origin/main --functions --plan   # the shards of it
    uv run python -m tools.mutation --base origin/main --functions --shard 1/4 \
        --result mutation-result-1.json                   # one shard of it, as CI runs it
    uv run python -m tools.mutation --join mutation-results --shards 4 \
        --ended success,success                           # the shards read together, as CI does
    uv run python -m tools.mutation --files src/pkg/a.py  # files named, a check by hand
    uv run python -m tools.mutation --all                 # every file under src/, nightly
    uv run python -m tools.mutation --all --shard 3/6     # the third of six parts of that
    uv run python -m tools.mutation --all --shard 3/6 --baseline mutmut-baseline.json \\
        --result mutation-result-3.json                   # that part, as the nightly run runs it
    uv run python -m tools.mutation --check mutation-results \\
        --baseline mutmut-baseline.json                   # the whole of that run, once
    uv run python -m tools.mutation --clean-temp           # the temporary roots left behind

mutmut makes the mutants and runs the tests on each. This says which files to mutate, starts
from a clean slate every time, reads what came out, and exits 1 unless every mutant was
caught by a test, or is on the allowlist (``mutmut-allowlist.txt``) with a reason.

The sessions mutmut runs keep their temporary files each under a root of its own, which the
session takes away when it ends: a plugin the driver has every session load does that
(``tools/mutation_temps.py``). A session that is killed before it ends leaves its root
behind, and every run takes such roots away before it starts, as ``--clean-temp`` does on its
own. On Linux the same plugin holds a session under a mutant to a memory allowance, so that a
test which runs into a loop a mutant made endless fails instead of taking the machine's memory.

The nightly run's parts are cut by the number of mutants in their files, as mutmut's own
generator counts them, so that the parts share the mutants and not the bytes. A file's bytes
say little of the work it is: one has a mutant to a dozen bytes of it, another to fifty.

With ``--functions`` a pull request's run mutates the functions the change touched in each
file, and judges their mutants alone; the whole of a file where the change cannot be put
inside functions (``changed_functions``). The gate is CI's to run. A run by hand is a
spot-check of a change: ``--functions`` for what CI runs for it, ``--files`` for the files
named, each whole, or neither for every file the change touched, whole.

On CI the gate on a change is cut into shards that share its mutants out and run at once,
one job each, so the slowest is the run's time. What the change is to judge is counted by
function, one function of a file (a file mutated whole is shared out by its functions), and
cut so that a shard has about ``MUTANTS_A_SHARD`` mutants; a function with more mutants than a
shard's share is cut across shards, each asked for its share of them by name. At most
``MAX_SHARDS`` run, and the plan leaves none empty. ``--plan`` says the cut, as a step's
output for the workflow, and with nothing to mutate why, for the summary of the run;
``--shard`` runs one shard and ``--result`` writes what it found; ``--join`` reads what every
attempt's shards wrote, by the newest of each, and fails unless the plan's job and every
shard's ended well and every result is there, right and ended with 0.

A mutant the tests did not settle is judged on the one run. With no entry at stake a time-out
counts as caught, as mutmut counts it, and is asked for no more: a run that gave it more time
would learn whether it survives at the cost of its time limit once more. A session that ended
without a verdict of its own, or a mutant that crashed, mutmut calls ``suspicious`` or
``segfault``, and these fail a run that goes by the statuses alone; here each is reported as
``inconclusive``, with what it changes, and fails nothing. Under an entry on the allowlist a
time-out is no verdict too: the entry stays. The gate on a change fails on more of them than
``unsettled_allowed``: that many is not the tests' own silence but something broken in the run,
and what its shards left with no verdict is held to the same rule read together. A nightly run's
part is told of them and failed on none of them.

The gate on a change runs no mutant the allowlist names: it is to fail on a survivor no entry
allows, and the nightly run is the one to judge an entry. The gate's sessions are told so, and
each ends before a test is collected and ends well, so that mutmut counts the mutant as one
that survived. The entry is held to the mutant's change as every entry is.

A mutant on the allowlist is not judged on one kill either. On a loaded machine a test fails
now and then under a mutant it cannot tell from the original, and mutmut counts the mutant
with the killed. In the nightly run such a mutant is asked for again, once, by name and under
the configuration of the first run. Killed again, its entry is refused as one the tests have
made unneeded, and the refusal names the tests that failed under it; not killed again, the
entry stays, and the kill is told as a warning of the run, with the test that failed the first
time. The sessions note what fails under a mutant for the run alone (``tools/mutation_temps.py``),
with what the test printed; the run says it, for each test that failed under a mutant an entry
allows and under one asked for again, as pytest tells a failure in the short form and without
the frames of pytest's, of pluggy's and of mutmut's own.

The nightly run is a ratchet. It fails on every survivor, and thousands survive it every
night, so with a baseline it is asked instead whether a part left more alive than the
baseline (``mutmut-baseline.json``) holds for the files in it, and a margin of two per cent
over that, rounded up: a part's count moves from one run to the next with nothing changed.
The baseline holds, file by file, the mutants that survived its run, and each part writes
what it found with the names of its survivors and the files it mutated, so that ``--check``
can say which verdicts are not the baseline run's. It reads the parts together: the night
passes only if every part reported, and none is over its baseline and margin, and, when the
workflow tells the check how the parts' job ended, that it ended in success: a part fails
on more than a result tells. Nothing writes the baseline: lowering a count is a pull
request, and no run raises one.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import NoReturn

from tools import mutation_temps

SOURCE = "src"
# Where mutmut copies the tree to, and keeps what it found.
MUTANTS = "mutants"
# mutmut reads its configuration from pyproject.toml, or else from setup.cfg. The first is
# the package's own, so the driver writes the second and takes it away after the run.
CONFIG = "setup.cfg"
# What is at the root and is not copied into mutmut's directory: what mutmut copies itself
# (src/ and tests/), the checkout, the environment, the caches, and its own directory.
# Everything else goes along, since the tests read it from the root: README.md, docs/,
# policies/ and .github/ today.
NOT_COPIED = frozenset(
    {
        SOURCE,
        "tests",
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        MUTANTS,
    }
)
# The mutants the tests may leave alive, each with a reason.
ALLOWLIST = "mutmut-allowlist.txt"
# What each part's baseline holds for it: a count of survivors, and their names. The margin
# is on top of the count.
BASELINE = "mutmut-baseline.json"
# How far past that a part may go: this share of its baseline, in per cent, rounded up. The
# count of a part's survivors is not the same from one run to the next: two runs of one code
# left 2, 7 and 9 more in three parts with nothing changed. A part is failed by more than
# the count can move.
MARGIN_PERCENT = 2
# The pytest plugin every session of a run loads by name, as the configuration written says:
# it keeps the sessions' temporary files apart. It is imported from the directory of the
# driver, which is put on the path of every mutmut started.
PLUGIN = "tools.mutation_temps"

# What mutmut calls a mutant that the run may go on past. A mutant is caught when a test
# fails on it. ``skipped`` is one mutmut left out on purpose, and ``caught by type check`` one
# the type checker refuses.
CAUGHT = frozenset({"killed", "skipped", "caught by type check"})
# What mutmut calls a mutant the tests did not settle: they ran out of their time on it
# (``timeout``), the session ended without a verdict of its own (``suspicious``), or it died
# (``segfault``). With no entry at stake a time-out counts as caught, as mutmut counts it, and
# is asked for no more. The other two are no verdict; and under an entry so is a time-out.
UNSETTLED = frozenset({"timeout", "suspicious", "segfault"})
# Said instead of the status of a mutant that came to no verdict: it is reported, and fails
# nothing. The gate on a change fails on more of them than ``unsettled_allowed``.
INCONCLUSIVE = "inconclusive"
# How many mutants the gate on a change may leave with no verdict: this many, and above it a
# thousandth of its mutants. A few are the tests' own silence on a loaded machine; many more is
# something of the run broken, and a gate that passed with every mutant unsettled would pass
# having judged nothing.
UNSETTLED_ALLOWED = 3
UNSETTLED_PER_MILLE = 1000
# One that no test reached. Said in the summary, and nothing more: what fails a run is a
# mutant that survives.
UNTESTED = "no tests"
# The gate on a change is cut into shards that share its mutants out, and run at once, one
# job each. Measured on CI, first in two shards (run 49288254763) and then in eight (run
# 49334569965), over the same 1,161 mutants: about nine minutes of a shard go before its first
# mutant runs — its checkout, the statistics, which run the whole test suite, and the clean run
# of the tests of its functions — and mutmut then runs its mutants on as many workers as the
# machine has processors. At 0.2 to 1.7 mutants a second, 150 are one and a half to twelve
# minutes more: eleven to twenty-two with the nine. The slowest of the eight took 22 minutes and
# the run 23, where the slowest of the two took 35 and the run 36: a function with more mutants
# than a shard's share is cut across shards, by name.
MUTANTS_A_SHARD = 150
MAX_SHARDS = 8
# What a shard of the gate on a change writes, and the artifact it is kept in: a directory of
# that name under the one the artifacts are downloaded to, holding the result file.
RESULT = "mutation-result-{}.json"
_KEPT = re.compile(r"mutation-result-(\d+)-attempt-(\d+)$")
# How GitHub says a job ended.
_ENDED = ("success", "failure", "cancelled", "skipped")


class MutationError(Exception):
    """The run could not be made. Said as it is, and the exit is 1."""


def changed_files(root: Path, base: str) -> list[str]:
    """The Python files under ``src/`` that ``HEAD`` has otherwise than ``base``, as it has
    them: added, copied, renamed or modified. What ``base`` and ``HEAD`` share is left out,
    whoever changed it."""
    done = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD", "--", SOURCE],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise MutationError(f"cannot read the base {base!r}: {done.stderr.strip()}")
    return sorted(name for name in done.stdout.splitlines() if name.endswith(".py"))


# What ``git diff -U0`` says of a hunk's place in the two files: the first line it takes away
# and how many, the first it puts in their place and how many.
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _functions_of(tree: ast.Module) -> dict[str, list[tuple[int, int]]]:
    """The lines of each function mutmut makes mutants of, by the name it gives it: a function
    at the top level of the module (``x_<name>``) and a method of a class at the top level
    (``xǁ<Class>ǁ<name>``), from its first decorator, or its ``def``, to its last line. What is
    nested in a function is inside it."""
    found: dict[str, list[tuple[int, int]]] = {}

    def add(name: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        first = node.decorator_list[0].lineno if node.decorator_list else node.lineno
        found.setdefault(name, []).append((first, node.end_lineno or first))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(f"x_{node.name}", node)
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add(f"xǁ{node.name}ǁ{sub.name}", sub)
    return found


def _function_at(spans: Mapping[str, list[tuple[int, int]]], line: int) -> str | None:
    """The function a line of a file is in, by the names ``_functions_of`` gives them."""
    for name, ranges in spans.items():
        if any(first <= line <= last for first, last in ranges):
            return name
    return None


def _is_nothing(line: str) -> bool:
    """Whether a line is no code: blank, or a comment's, whoever's it is."""
    text = line.strip()
    return not text or text.startswith("#")


def _git_says(root: Path, *args: str) -> str | None:
    """What ``git <args>`` prints in ``root``, or ``None`` where git fails."""
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def _touched_functions(root: Path, base: str, name: str) -> tuple[str, ...] | None:
    """The functions of the file ``name`` the change from ``base`` touched, or ``None`` for the
    whole file, where the change cannot be put inside functions.

    A hunk is read on both sides: what it puts in, by the lines of the file as it stands, and
    what it takes away, by the lines of the file at the base. A line that is in a function
    selects it; a blank line or a comment's between functions selects nothing. Any other line
    outside every function — module-level code, an import, a constant, a class attribute — is
    the whole file, since any function may be changed in what it sees. So is a hunk that
    touches two functions, and a function taken away whole or renamed: those that called it
    are changed too. A file that is new, renamed or unparsable is the whole file."""
    status = _git_says(root, "diff", "--name-status", f"{base}...HEAD", "--", name) or ""
    if not status.startswith("M\t"):
        return None
    merge = (_git_says(root, "merge-base", base, "HEAD") or "").strip()
    was, now = _git_says(root, "show", f"{merge}:{name}"), _git_says(root, "show", f"HEAD:{name}")
    if was is None or now is None:
        return None
    try:
        was_spans, now_spans = _functions_of(ast.parse(was)), _functions_of(ast.parse(now))
    except SyntaxError:
        return None
    was_lines, now_lines = was.split("\n"), now.split("\n")
    touched: set[str] = set()
    diff = _git_says(root, "diff", "-U0", "--no-color", f"{base}...HEAD", "--", name) or ""
    for text in diff.splitlines():
        found = _HUNK.match(text)
        if found is None:
            continue
        away = int(found[2] or "1")
        put = int(found[4] or "1")
        was_in: set[str] = set()
        for number in range(int(found[1]), int(found[1]) + away):
            function = _function_at(was_spans, number)
            if function is None:
                if not _is_nothing(was_lines[number - 1]):
                    return None
            else:
                was_in.add(function)
        now_in: set[str] = set()
        for number in range(int(found[3]), int(found[3]) + put):
            function = _function_at(now_spans, number)
            if function is None:
                if not _is_nothing(now_lines[number - 1]):
                    return None
            else:
                now_in.add(function)
        names = was_in | now_in
        if len(names) > 1:
            return None
        for function in names:
            if function not in now_spans:
                return None
            touched.add(function)
    return tuple(sorted(touched)) or None


def _mutant_names(root: Path, name: str) -> tuple[str, ...]:
    """The names mutmut's generator gives the mutants of the source file ``name`` under
    ``root``, as it gives them: without the module, ``x_f__mutmut_1``. A file that cannot be
    read, or that mutmut refuses, fails the run and is named, as one that does not parse is.
    The generator is asked for when the parts are cut and the functions selected, and is not
    needed before."""
    try:
        text = (root / name).read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise MutationError(f"{name}: not text ({error})") from error
    except OSError as error:
        raise MutationError(f"{name}: cannot be read ({error})") from error
    return _generated(name, text)


@functools.cache
def _generated(name: str, text: str) -> tuple[str, ...]:
    """The mutants of the file ``name`` holding ``text``, made once for that content in a run.
    For a large file the generating is the slow step of a plan, and a plan asks twice — which
    functions have mutants, and how many each — as a shard job does again for its part."""
    try:
        from mutmut.mutation.file_mutation import mutate_file_contents
    except ImportError as error:
        raise MutationError("mutmut is not installed: uv sync --all-groups") from error
    try:
        return tuple(mutate_file_contents(name, text).mutant_names)
    except Exception as error:  # mutmut's ways of refusing a file are its own
        raise MutationError(f"{name}: mutmut makes no mutant of it ({error})") from error


def changed_functions(root: Path, base: str) -> dict[str, tuple[str, ...] | None]:
    """What a change is to mutate, file by file: each Python file under ``src/`` that ``HEAD``
    has otherwise than ``base``, and of it the functions the change touched, by the names
    mutmut gives them — or ``None`` for the whole file
    (``_touched_functions``). Of a file cut to functions, only those mutmut makes mutants of
    are asked for: mutmut stops on a name no mutant has. A file left with none is left out, as
    a file with nothing to mutate is."""
    found: dict[str, tuple[str, ...] | None] = {}
    for name in changed_files(root, base):
        touched = _touched_functions(root, base, name)
        if touched is not None:
            made = {mutant.rsplit("__mutmut_", 1)[0] for mutant in _mutant_names(root, name)}
            touched = tuple(function for function in touched if function in made)
            if not touched:
                continue
        found[name] = touched
    return found


def _module_of(name: str) -> str:
    """The module of a file under ``src/``, as mutmut begins the name of each of its mutants."""
    return name.removeprefix(f"{SOURCE}/").removesuffix(".py").replace("/", ".")


def mutant_patterns(name: str, functions: tuple[str, ...] | None) -> list[str]:
    """What asks ``mutmut run`` for the mutants of ``functions`` in the file ``name``: the globs
    it matches the whole name of a mutant against. A function's mutants end in
    ``x_f__mutmut_<n>`` and a method's in ``xǁCǁm__mutmut_<n>``; a file's whole are those of
    its functions and of its methods."""
    module = _module_of(name)
    if functions is None:
        return [f"{module}.x_*", f"{module}.xǁ*"]
    return [f"{module}.{function}__mutmut_*" for function in functions]


def every_file(root: Path) -> list[str]:
    """Every Python file under ``src/``. A directory that cannot be looked into fails the
    run and is named: what it holds is not passed over as if it were nothing."""
    found: list[str] = []

    def refused(error: OSError) -> NoReturn:
        name = Path(error.filename).relative_to(root).as_posix()
        raise MutationError(f"{name}: cannot be read ({error})") from error

    for directory, _, names in os.walk(root / SOURCE, onerror=refused):
        found += [
            (Path(directory) / name).relative_to(root).as_posix()
            for name in names
            if name.endswith(".py")
        ]
    return sorted(found)


def with_something_to_mutate(root: Path, files: list[str]) -> list[str]:
    """Those of ``files`` that define a function or a method, which is all mutmut mutates.
    A file that does not parse fails the run: its tests cannot have run either. A file the
    disk refuses to give, or gives in bytes that are not text, fails it too, and is named
    as the other is."""
    kept = []
    for name in files:
        try:
            text = (root / name).read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise MutationError(f"{name}: not text ({error})") from error
        except OSError as error:
            raise MutationError(f"{name}: cannot be read ({error})") from error
        try:
            tree = ast.parse(text, filename=name)
        except SyntaxError as error:
            raise MutationError(f"{name} does not parse: {error}") from error
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in ast.walk(tree)
        ):
            kept.append(name)
    return kept


def clear_pycache(root: Path) -> int:
    """Delete every ``__pycache__`` directory under ``root``, however deep, and say how many
    went. Not ``.git``, ``.venv`` or mutmut's own directory: nothing in those is the source's.

    A .pyc is matched to its source by mtime and size alone. One left by a source that
    changed and changed back, or was put back with its mtime kept, as a mutation run does
    when it restores what it mutated, is taken for the source's own. Cleared before every
    run, none is."""
    left_alone = {".git", ".venv", MUTANTS}
    cleared = 0
    for directory, subdirectories, _ in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in left_alone]
        if "__pycache__" in subdirectories:
            shutil.rmtree(Path(directory) / "__pycache__")
            subdirectories.remove("__pycache__")
            cleared += 1
    return cleared


def mutants_in(root: Path, name: str) -> int:
    """How many mutants mutmut makes of the source file ``name`` under ``root``, by the
    generator mutmut runs itself: the count a run reports for the file. A file that cannot
    be read, or that mutmut refuses, fails the run and is named, as one that does not parse
    is."""
    return len(_mutant_names(root, name))


@dataclass(frozen=True)
class Unit:
    """What a shard is given: a file, or one function of it, with the mutants the generator
    makes of it. ``function`` is the name mutmut gives the function's mutants (``x_f``,
    ``xǁClassǁf``), or nothing for the whole file. ``names`` are its mutants as they are named
    for mutmut, in the order the generator numbers them, where the driver knows them: a
    function of the gate on a change, never a file of a nightly run's part. A function with
    more mutants than a shard's share comes in parts (``cut``), each a share: ``names`` its
    own mutants and ``of`` how many the function has; a unit that is no share has ``of`` as
    nothing."""

    file: str
    function: str | None
    mutants: int
    names: tuple[str, ...] = ()
    of: int | None = None


def _named(unit: Unit) -> str:
    """The unit as a mutant's name begins: the module and the function, or the module of a
    file mutated whole; of a share, how many of its function's mutants it holds."""
    module = _module_of(unit.file)
    if unit.function is None:
        return f"{module} (the whole file)"
    if unit.of is None:
        return f"{module}.{unit.function}"
    return f"{module}.{unit.function} ({unit.mutants} of its {unit.of} mutants)"


def units_of(
    root: Path, files: list[str], functions: Mapping[str, tuple[str, ...] | None] | None
) -> list[Unit]:
    """What a run of ``files`` is to judge, in the units a shard is given: one function of a
    file, with the mutants the generator makes of it, by name. With ``functions``, the
    functions it names of each file. A file it holds nothing for, or leaves out, is mutated
    whole, and each of its functions that has mutants is a unit, as each is with no
    ``functions`` at all: a shard is never one file, or the cut would be as lopsided as the
    files. Sorted, by file and by function."""
    units = []
    for name in files:
        module = _module_of(name)
        named: dict[str, list[str]] = {}
        for mutant in _mutant_names(root, name):
            named.setdefault(mutant.rsplit("__mutmut_", 1)[0], []).append(f"{module}.{mutant}")
        cut_to = functions.get(name) if functions is not None else None
        units += [
            Unit(name, function, len(named.get(function, ())), tuple(named.get(function, ())))
            for function in (sorted(named) if cut_to is None else cut_to)
        ]
    return sorted(units, key=lambda unit: (unit.file, unit.function or ""))


def _shares(unit: Unit, share: int) -> list[Unit]:
    """``unit`` in as many parts as keep each within ``share`` mutants, as even as may be, each
    holding the mutants the generator numbers next after the last's; the unit itself where it
    has no more than that, or no names to be cut by."""
    if not unit.names or unit.mutants <= share:
        return [unit]
    parts = -(-unit.mutants // share)
    each = -(-unit.mutants // parts)
    return [
        replace(unit, mutants=len(piece), names=piece, of=unit.mutants)
        for piece in (unit.names[at : at + each] for at in range(0, unit.mutants, each))
    ]


def cut(units: Sequence[Unit], count: int) -> list[list[Unit]]:
    """``units`` in ``count`` parts, and the parts hold about as many mutants each as the units
    allow. A unit with more mutants than a part's share is cut into shares first (``_shares``);
    then the one with the most mutants goes into the emptiest part, then the next, so no part
    is out of line by more than one of them. No mutant is in two parts. Each part is given
    back sorted, by file and by function."""
    made = sum(unit.mutants for unit in units)
    by_mutants = sorted(
        (piece for unit in units for piece in _shares(unit, -(-made // count))),
        key=lambda unit: (-unit.mutants, unit.file, unit.function or ""),
    )
    loads = [0] * count
    parts: list[list[Unit]] = [[] for _ in range(count)]
    for unit in by_mutants:
        emptiest = min(range(count), key=lambda part: (loads[part], part))
        parts[emptiest].append(unit)
        loads[emptiest] += unit.mutants
    return [sorted(part, key=lambda unit: (unit.file, unit.function or "")) for part in parts]


def shards_for(units: Sequence[Unit]) -> int:
    """How many shards to cut ``units`` into: as many as give each about ``MUTANTS_A_SHARD``
    mutants, and no more than ``MAX_SHARDS``. A function with more mutants than a shard's
    share is cut across shards, so one function alone is as many shards as its mutants call
    for. Nothing for nothing."""
    if not units:
        return 0
    made = sum(unit.mutants for unit in units)
    return max(1, min(MAX_SHARDS, -(-made // MUTANTS_A_SHARD)))


def plan(
    root: Path, files: list[str], functions: Mapping[str, tuple[str, ...] | None] | None
) -> tuple[int, list[list[Unit]]]:
    """The gate on ``files`` as shards: how many, and the units of each."""
    units = units_of(root, files, functions)
    count = shards_for(units)
    return count, cut(units, count)


def shard(root: Path, files: list[str], index: int, count: int) -> list[str]:
    """Part ``index`` (of ``count``, from 1) of ``files``, each a unit of its own: every file
    is in one part, and the parts hold about as many mutants each as the files allow
    (``cut``). The part is given back sorted, as ``files`` are."""
    part = cut([Unit(name, None, mutants_in(root, name)) for name in files], count)[index - 1]
    return [unit.file for unit in part]


def copied_along(root: Path) -> list[str]:
    """What else at ``root`` goes into mutmut's directory for the tests to read, by name, a
    directory's with its slash, as mutmut writes them."""
    return sorted(
        path.name + ("/" if path.is_dir() else "")
        for path in root.iterdir()
        if path.name not in NOT_COPIED
    )


def write_config(root: Path, files: list[str] | None) -> Path:
    """Write what mutmut is to do into ``setup.cfg``: all of ``src/`` is its to copy, ``files``
    alone, when given, its to mutate, and every session it runs is to load the plugin that
    keeps the sessions' temporary files apart (``tools/mutation_temps.py``). A mutant's tests
    take the time mutmut gives them on its own. The file written."""
    config = root / CONFIG
    if config.exists():
        raise MutationError(
            f"{CONFIG} is here already. The driver writes its own and takes it away after "
            "the run, so move yours aside first."
        )
    lines = ["[mutmut]", f"source_paths = {SOURCE}"]
    along = copied_along(root)
    if along:
        lines.append("also_copy =")
        lines += [f"    {path}" for path in along]
    if files is not None:
        lines.append("only_mutate =")
        lines += [f"    {name}" for name in files]
    lines += ["pytest_add_cli_args =", "    -p", f"    {PLUGIN}"]
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config


def _mutmut() -> str:
    """The mutmut executable: beside this interpreter, or wherever the PATH has it."""
    beside = Path(sys.executable).with_name("mutmut")
    if beside.is_file():
        return str(beside)
    found = shutil.which("mutmut")
    if found is None:
        raise MutationError("mutmut is not installed: uv sync --all-groups")
    return found


_HERE = Path(__file__).resolve().parents[1]


def _notes_dir() -> Path:
    """Where this run keeps what its sessions note for it: a directory named as a session's
    temporary root, with this process's number, so that the sweep of a later run takes it away
    if this one is killed before it takes it away itself."""
    return mutation_temps.notes_of(os.getpid())


# What the sessions note in, under the run's directory: each test that fails under a mutant.
FAILED = "failed"

# Why the run tells of a test that failed under a mutant: the mutant is one an entry allows,
# or it was asked for again.
ALLOWED = "which an entry allows"
ASKED_AGAIN = "asked for again"


@dataclass(frozen=True)
class Failure:
    """A test that failed under a mutant, as its session noted it: the test, and what it
    printed when it failed."""

    test: str
    trace: str


def _failed_under() -> dict[str, list[Failure]]:
    """The tests the sessions noted as failing under each mutant, by the mutant's name, out of
    what was noted since this was last asked; which is then taken away."""
    where = _notes_dir() / FAILED
    try:
        lines = where.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    where.unlink()
    failed: dict[str, list[Failure]] = {}
    for line in lines:
        try:
            name, _, test, trace = json.loads(line)
        except ValueError:
            # Two sessions wrote into the file at once and their notes met in the middle: half
            # a note names no test.
            continue
        failed.setdefault(name, []).append(Failure(test, trace))
    return failed


def _told_of(
    names: Iterable[str], failed: Mapping[str, Sequence[Failure]], why: str
) -> tuple[tuple[str, str, str, str], ...]:
    """What is to be told of the tests that failed under the mutants ``names``: for each, the
    mutant's name, why it is told of (``why``), the test and what the test printed."""
    return tuple(
        (name, why, failure.test, failure.trace)
        for name in sorted(names)
        for failure in failed.get(name, ())
    )


def _tell_of_failures(failures: Sequence[tuple[str, str, str, str]]) -> None:
    """Say of each test that failed under a mutant an entry allows, or under one asked for
    again: the test, the mutant and which of the two, and what the test printed when it failed,
    as its session noted it. A test's name says nothing of why it failed: what it printed is
    what tells a test that fails now and then from one that has grown able to kill."""
    for name, why, test, trace in failures:
        print(f"mutation: {test} failed under {name}, {why}:")
        for line in trace.splitlines():
            print(f"    {line}")


def _mutmut_in(
    root: Path, *args: str, stream: bool = False, skip_allowlisted: bool = False
) -> subprocess.CompletedProcess[str]:
    """``mutmut <args>``, run in ``root`` with the directory of this driver first on the path:
    the sessions mutmut runs load the plugin by its name, out of the configuration, and
    nothing else puts that directory there for them. The sessions are told where to note the
    tests that fail under a mutant, and with ``skip_allowlisted`` to run no mutant the allowlist
    names, and without it otherwise whatever this run was started in. Its output is passed
    through when ``stream`` is set, and captured otherwise."""
    given = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    on_the_path = [str(_HERE), *(path for path in given if path)]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(on_the_path),
        mutation_temps.FAILED_TESTS: str(_notes_dir() / FAILED),
    }
    # What the run says of skipping is its own: a nightly part started inside the gate's own
    # run, where the suite's tests are run to make the statistics, is the nightly run's still.
    env.pop(mutation_temps.SKIP_ALLOWLISTED, None)
    if skip_allowlisted:
        env[mutation_temps.SKIP_ALLOWLISTED] = "1"
    if stream:
        return subprocess.run([_mutmut(), *args], cwd=root, check=False, text=True, env=env)
    return subprocess.run(
        [_mutmut(), *args], cwd=root, capture_output=True, text=True, check=False, env=env
    )


@dataclass(frozen=True)
class Mutant:
    name: str
    status: str


def _is_asked(name: str, asked: Sequence[str]) -> bool:
    """Whether a pattern the run gave mutmut names the mutant ``name``. With none given, every
    mutant is the run's."""
    return not asked or any(fnmatch.fnmatch(name, pattern) for pattern in asked)


def read_results(
    root: Path, asked: Sequence[str] = (), skip_allowlisted: bool = False
) -> list[Mutant]:
    """Every mutant mutmut made, with what it found, as ``mutmut results`` tells them. With
    ``asked``, the patterns the run gave mutmut, only the mutants a pattern names: the others
    were not asked for, and their ``not checked`` is not a mutant the run forgot. mutmut is
    asked as the run asks it, told with ``skip_allowlisted`` what kind of run it is for."""
    done = _mutmut_in(root, "results", "--all", "true", skip_allowlisted=skip_allowlisted)
    if done.returncode != 0:
        raise MutationError(f"cannot read mutmut's results: {done.stderr.strip()}")
    mutants = []
    for line in done.stdout.splitlines():
        name, _, status = line.strip().partition(": ")
        if name and status and _is_asked(name, asked):
            mutants.append(Mutant(name, status))
    if not mutants:
        raise MutationError("mutmut made no mutant, so nothing was checked")
    return mutants


@dataclass(frozen=True)
class Change:
    """A mutant as ``mutmut show`` tells it: where it is, and the lines it changes."""

    where: str
    diff: str


def read_change(shown: str) -> Change:
    """``where`` and ``diff`` out of what ``mutmut show`` printed for one mutant: the first
    line it changes, which is not the first line of the hunk around it."""
    file = ""
    old = new = 0
    first: int | None = None
    changed = []
    for text in shown.splitlines():
        if text.startswith("--- "):
            file = re.sub(r"^--- (?:a/)?", "", text)
        elif match := re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", text):
            old, new = int(match[1]), int(match[2])
        elif text[:1] in ("-", "+") and not text.startswith(("--- ", "+++ ")):
            changed.append(text)
            if first is None:
                first = old if text[0] == "-" else new
            if text[0] == "-":
                old += 1
            else:
                new += 1
        elif text[:1] == " ":
            old += 1
            new += 1
    return Change(f"{file}:{first}", "\n".join(changed))


def _sweep() -> int:
    """Take away the temporary roots that sessions left behind, and say how many
    (``mutation_temps.clean_temp``). A temporary directory that cannot be looked into fails
    the run and is named: the sessions cannot make their roots in it either."""
    try:
        return mutation_temps.clean_temp()
    except OSError as error:
        raise MutationError(f"cannot look into the temporary directory: {error}") from error


def _ask_again(
    root: Path,
    files: list[str] | None,
    mutants: Sequence[Mutant],
    asked: Sequence[str] = (),
    killed: Collection[str] = frozenset(),
    skip_allowlisted: bool = False,
) -> tuple[list[Mutant], dict[str, str]]:
    """Run once more, by name and under the configuration of the first run, the mutants in
    ``killed``, which an entry allows and which a test is said to have killed; and give back
    what the run is to go by: every mutant the run was asked for as it stands now, and by name
    those of ``killed`` that came to no verdict, with the status they have. That is ``not
    checked`` where mutmut threw the first verdict away and the run then ended before the
    mutant came up, and ``killed once`` where the second run gave no verdict on it: one kill is
    none. A mutant that came to a verdict, killed or survived, is left out of the second: it is
    judged with the rest. The results are read through ``asked``, the patterns the run gave
    mutmut: the mutants of a function the run was not asked for are left as they were the first
    time, and judged no more now.

    The configuration is the first run's: the same time limit, and the same mutants left out
    where the run is the gate on a change (``skip_allowlisted``)."""
    killed = set(killed)
    if killed:
        print(
            f"mutation: asking again for {len(killed)} mutant(s) an entry allows that a test killed"
        )
    config = write_config(root, files)
    try:
        done = _mutmut_in(
            root, "run", *sorted(killed), stream=True, skip_allowlisted=skip_allowlisted
        )
    finally:
        config.unlink(missing_ok=True)
    if done.returncode != 0:
        print(
            f"mutation: mutmut could not ask again for them (exit {done.returncode})",
            file=sys.stderr,
        )
    failed = False
    try:
        after = read_results(root, asked, skip_allowlisted=skip_allowlisted)
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
        after = list(mutants)
        # Nothing of the second run can be read: what each had the first time is no verdict.
        failed = True
    still = {
        mutant.name: "killed once"
        for mutant in after
        if mutant.name in killed and (failed or mutant.status not in CAUGHT | {"survived"})
    }
    return [
        replace(mutant, status=INCONCLUSIVE) if mutant.name in still else mutant for mutant in after
    ], still


def unsettled_allowed(mutants: int) -> int:
    """How many of the ``mutants`` of the gate on a change may come to no verdict without failing
    it:
    ``UNSETTLED_ALLOWED``, and above that a thousandth of them."""
    return max(UNSETTLED_ALLOWED, mutants // UNSETTLED_PER_MILLE)


def _tell_of_unsettled(
    unsettled: Mapping[str, str], changes: Mapping[str, str], of: int | None = None
) -> None:
    """Say of each mutant that came to no verdict, with what it changes: in the log, as a
    warning to the run, and in the step's summary where the runner gives one. Each is not caught
    either, and none is failed on. Given ``of``, how many mutants the run had: more with no
    verdict than it may leave fails the gate, and that is said."""
    if not unsettled:
        return
    allowed = unsettled_allowed(of) if of is not None else None
    if allowed is not None and len(unsettled) > allowed:
        print(
            f"mutation: {len(unsettled)} mutant(s) the tests gave no verdict on: more than the "
            f"{allowed} a run of {of:,} mutants may leave: the run fails"
        )
        told = "More of them than the run may leave: it fails."
    else:
        print(
            f"mutation: {len(unsettled)} mutant(s) the tests gave no verdict on: inconclusive, "
            "and not failed on"
        )
        told = "The tests gave no verdict on these. Not failed on, and not caught either."
    said = [f"## Mutants the tests did not settle: {len(unsettled)}", "", told, ""]
    for name, status in sorted(unsettled.items()):
        change = read_change(changes[name])
        print(f"{INCONCLUSIVE}  {name}  {status}  {change.where}")
        print(change.diff)
        print(f"::warning::mutation: {name} is inconclusive ({status}), {change.where}")
        said += [f"- `{name}`: {status}, `{change.where}`", "", "```diff", change.diff, "```", ""]
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as to:
            to.write("\n".join(said) + "\n")


@dataclass(frozen=True)
class Gate:
    """A shard of the gate on a change: which it is, and where it writes what it found."""

    shard: int
    of: int
    path: Path


@dataclass(frozen=True)
class GateResult:
    """What a shard of the gate on a change found: how many mutants under each status, and of
    the mutants that fail the gate, of the entries refused and of the mutants that came to no
    verdict, what ``mutmut show`` said of each; and of the tests that failed under a mutant an
    entry allows or one asked for again, what each printed. With how the shard ended."""

    shard: int
    of: int
    files: tuple[str, ...]
    allowlisted: int
    found: dict[str, int]
    survivors: tuple[str, ...]
    refused: tuple[tuple[int, str, str], ...]
    unsettled: tuple[str, ...]
    failures: tuple[tuple[str, str, str, str], ...]
    exit: int


def _told(shown: str) -> tuple[str, str]:
    """The name of a mutant and its status, out of the first line of what ``mutmut show``
    printed for it: ``# <name>: <status>``."""
    name, _, status = shown.partition("\n")[0].removeprefix("# ").rpartition(": ")
    return name, status


def _summary(found: Mapping[str, int], allowed: int) -> str:
    """The count of mutants under each status, the killed and the survived first, then of
    those that survived how many are on the allowlist, and how many came to no verdict."""
    said = [f"{found.get('killed', 0)} killed", f"{found.get('survived', 0)} survived"]
    if allowed:
        said.append(f"{allowed} on the allowlist")
    if found.get(INCONCLUSIVE):
        said.append(f"{found[INCONCLUSIVE]} inconclusive")
    said += [
        f"{count} {status}"
        for status, count in sorted(found.items())
        if status not in ("killed", "survived", INCONCLUSIVE)
    ]
    return f"{sum(found.values())} mutants: {', '.join(said)}"


def _tell(result: GateResult, heading: str | None = None) -> None:
    """Say what a shard found, as the reading of the shards does for each: its count; every
    mutant that fails the gate, with what it changes and the line that would allow it; every
    entry refused; and every mutant that came to no verdict, as a warning of the run and in
    the step's summary where the runner gives one."""
    if heading is not None:
        print(heading)
    changes = {shown: read_change(shown) for shown in result.survivors}
    for shown in result.survivors:
        print(f"survived  {_told(shown)[0]}  {changes[shown].where}")
        print(changes[shown].diff)
    if result.survivors:
        print(
            f"mutation: to let one through that is equivalent, add its line to {ALLOWLIST} "
            "with the reason:"
        )
        for shown in result.survivors:
            print(f"{_told(shown)[0]}@{fingerprint(changes[shown])}: ")
    for line, name, why in result.refused:
        print(f"mutation: {ALLOWLIST}:{line}: {name}: {why}")
    _tell_of_failures(result.failures)
    _tell_of_unsettled(
        {_told(shown)[0]: _told(shown)[1] for shown in result.unsettled},
        {_told(shown)[0]: shown for shown in result.unsettled},
    )


def _table(results: Sequence[GateResult]) -> None:
    """The shards in the step's summary where the runner gives one: a row for each."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary or not results:
        return
    said = [
        f"## The gate's shards: {len(results)}",
        "",
        "| shard | mutants | killed | survived | on the allowlist | inconclusive | ended |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in results:
        found = Counter(result.found)
        said.append(
            f"| {result.shard} of {result.of} | {sum(found.values())} | {found['killed']} | "
            f"{found['survived']} | {result.allowlisted} | {found[INCONCLUSIVE]} | "
            f"{'failed' if result.exit else 'passed'} |"
        )
    with open(summary, "a", encoding="utf-8") as to:
        to.write("\n".join(said) + "\n\n")


def write_gate(result: GateResult, path: Path) -> None:
    """Write what a shard found to ``path``, as JSON: what ``read_gate`` reads back."""
    path.write_text(json.dumps(asdict(result), indent=1), encoding="utf-8")


def read_gate(text: str, where: str) -> GateResult:
    """A shard's result out of what it wrote, with what is wrong with it said and ``where``
    it is: not JSON, or not what a shard writes."""
    fields = GateResult.__dataclass_fields__

    def refused(what: str) -> NoReturn:
        raise MutationError(f"{where}: {what}")

    try:
        read = json.loads(text)
    except ValueError:
        refused("not JSON")
    assert isinstance(read, object)
    if not isinstance(read, dict) or set(read) != set(fields):
        refused("is not what a shard writes")
    numbers = ("shard", "of", "allowlisted", "exit")
    if any(not isinstance(read[key], int) or isinstance(read[key], bool) for key in numbers):
        refused("is not what a shard writes: a count is not a number")
    if not (
        isinstance(read["files"], list)
        and all(isinstance(name, str) for name in read["files"])
        and isinstance(read["found"], dict)
        and all(
            isinstance(status, str) and isinstance(count, int)
            for status, count in read["found"].items()
        )
        and all(
            isinstance(read[key], list) and all(isinstance(shown, str) for shown in read[key])
            for key in ("survivors", "unsettled")
        )
        and isinstance(read["refused"], list)
        and all(
            isinstance(entry, list)
            and len(entry) == 3
            and isinstance(entry[0], int)
            and isinstance(entry[1], str)
            and isinstance(entry[2], str)
            for entry in read["refused"]
        )
        and isinstance(read["failures"], list)
        and all(
            isinstance(failed, list)
            and len(failed) == 4
            and all(isinstance(part, str) for part in failed)
            for failed in read["failures"]
        )
    ):
        refused("is not what a shard writes")
    return GateResult(
        shard=read["shard"],
        of=read["of"],
        files=tuple(read["files"]),
        allowlisted=read["allowlisted"],
        found=dict(read["found"]),
        survivors=tuple(read["survivors"]),
        refused=tuple((entry[0], entry[1], entry[2]) for entry in read["refused"]),
        unsettled=tuple(read["unsettled"]),
        failures=tuple((failed[0], failed[1], failed[2], failed[3]) for failed in read["failures"]),
        exit=read["exit"],
    )


def _newest(where: Path, part: int) -> tuple[Path, int] | None:
    """The result of shard ``part`` as the last attempt that kept one kept it, with that
    attempt's number; nothing when no attempt did. A re-run of the failed shards alone keeps
    what the others wrote before, and nothing of a shard is read but its newest."""
    kept = []
    for directory in sorted(where.iterdir()):
        found = _KEPT.fullmatch(directory.name)
        if found and int(found[1]) == part:
            kept.append((int(found[2]), directory))
    if not kept:
        return None
    attempt, directory = max(kept, key=lambda kept: kept[0])
    return directory / RESULT.format(part), attempt


def join(where: Path, shards: int | None, ended: Sequence[str]) -> int:
    """The gate on a change, read from what its shards wrote under ``where``: 0 when the
    plan's job and every shard's ended well, every shard's result is there and right, no
    shard found a survivor or a refused entry, and no more mutants than the run may leave came
    to no verdict; 1 otherwise. ``shards`` is how many the plan
    cut, and nothing when the plan said no number. ``ended`` is how the plan's job and the
    shards' ended, which is GitHub's to say: a shard that failed before it wrote its result,
    was cancelled, or never ran is in no file."""
    problems: list[str] = []
    if ended[0] != "success":
        problems.append(f"the plan's job ended {ended[0]}")
    if shards is None:
        problems.append("the plan said no number of shards")
    elif shards == 0:
        if ended[1] != "skipped":
            problems.append(f"the shards' job ended {ended[1]}")
        print("mutation: nothing to mutate: the plan cut no shard")
    else:
        if ended[1] != "success":
            problems.append(f"the shards' job ended {ended[1]}")
        results = []
        for part in range(1, shards + 1):
            try:
                newest = _newest(where, part) if where.is_dir() else None
                if newest is None:
                    problems.append(f"shard {part} of {shards} kept no result")
                    continue
                path, _ = newest
                result = read_gate(path.read_text(encoding="utf-8"), str(path))
                if (result.shard, result.of) != (part, shards):
                    raise MutationError(f"{path}: says it is shard {result.shard} of {result.of}")
            except (MutationError, OSError, UnicodeDecodeError) as error:
                problems.append(str(error))
                continue
            results.append(result)
        _table(results)
        for result in results:
            said = _summary(result.found, result.allowlisted)
            _tell(result, f"mutation: shard {result.shard} of {result.of}: {said}")
        if results:
            found: Counter[str] = Counter()
            for result in results:
                found.update(result.found)
            allowed = sum(result.allowlisted for result in results)
            print(f"mutation: {_summary(found, allowed)}")
            if allowed:
                print(
                    "mutation: those on the allowlist were not run: the nightly run judges them "
                    "and their entries"
                )
            # Read together: what no shard had too many of may be too many of the whole run.
            mutants = sum(found.values())
            if found[INCONCLUSIVE] > unsettled_allowed(mutants):
                problems.append(
                    f"{found[INCONCLUSIVE]} mutant(s) in all the tests gave no verdict on: more "
                    f"than the {unsettled_allowed(mutants)} the {mutants:,} mutants of the shards "
                    "may leave"
                )
        problems += [
            f"shard {result.shard} of {result.of} ended with {result.exit}"
            for result in results
            if result.exit
        ]
    for problem in problems:
        print(f"mutation: {problem}", file=sys.stderr)
    return 1 if problems else 0


def run(
    root: Path,
    files: list[str],
    *,
    everything: bool,
    ratchet: Ratchet | None = None,
    functions: Mapping[str, tuple[str, ...] | None] | None = None,
    shares: Sequence[Unit] = (),
    gate: Gate | None = None,
) -> int:
    """Mutate ``files`` (or everything under ``src/``) in ``root``. 0 when each mutant was
    caught, or is on the allowlist as it was entered, or came to no verdict; where there is no
    ``ratchet``, so long as no more did than ``unsettled_allowed``; 1 otherwise.
    Under a ``ratchet``, a part passes with as many survivors as the baseline holds for the
    files in it and the margin on that (``limit``), and no more.

    With ``functions``, each file it names functions of is cut to those, the ones a change
    touched (``changed_functions``): mutmut is asked for their mutants alone, and the run
    judges those alone. A file it holds nothing for, or leaves out, is mutated whole, and with
    no ``functions`` at all mutmut is asked for nothing by name, as it always was. With
    ``shares``, the functions a shard holds a share of because they were cut across shards,
    mutmut is asked for the mutants of each share by name.

    With a ``gate``, the run is that shard of the gate on a change, and writes what it found
    to the gate's path for ``join`` to read."""
    # What the sessions of a run that was killed left behind goes first: no root of this
    # run's is to lie among them.
    print(f"mutation: removed {_sweep()} temporary root(s) left behind")
    # What this run's sessions note for it is kept apart, and taken away however the run ends.
    notes = _notes_dir()
    notes.mkdir()
    try:
        return _run(
            root,
            files,
            everything=everything,
            ratchet=ratchet,
            functions=functions,
            shares=shares,
            gate=gate,
        )
    finally:
        shutil.rmtree(notes, ignore_errors=True)


def _run(
    root: Path,
    files: list[str],
    *,
    everything: bool,
    ratchet: Ratchet | None,
    functions: Mapping[str, tuple[str, ...] | None] | None,
    shares: Sequence[Unit],
    gate: Gate | None,
) -> int:
    """The run itself, as ``run`` tells it, with ``run``'s directory of notes in place."""
    # The allowlist is read first: it is what the run is held to, and a run of an hour or two
    # is not to end in finding that it could not be read.
    allowlist = root / ALLOWLIST
    try:
        held = allowlist.read_text(encoding="utf-8") if allowlist.is_file() else ""
    except UnicodeDecodeError as error:
        raise MutationError(f"{ALLOWLIST}: not text ({error})") from error
    except OSError as error:
        raise MutationError(f"{ALLOWLIST}: cannot be read ({error})") from error
    entries = read_allowlist(held)
    print(f"mutation: mutating {len(files)} file(s): {' '.join(files)}")
    for name in files:
        touched = functions.get(name) if functions is not None else None
        if touched:
            print(f"mutation: {name}: the functions the change touched: {' '.join(touched)}")
    for unit in shares:
        lowest = unit.names[0].rsplit("__mutmut_", 1)[1]
        highest = unit.names[-1].rsplit("__mutmut_", 1)[1]
        print(
            f"mutation: {unit.file}: mutants {lowest} to {highest} of its {unit.of}, by name: "
            "the function is cut across shards"
        )
    asked = (
        []
        if functions is None
        else [pattern for name in files for pattern in mutant_patterns(name, functions.get(name))]
    ) + [mutant for unit in shares for mutant in unit.names]
    # mutmut keeps its verdicts from one run to the next. This one earns all of them again.
    shutil.rmtree(root / MUTANTS, ignore_errors=True)
    print(f"mutation: cleared {clear_pycache(root)} __pycache__ directories")
    # The gate on a change, a run with no ratchet, judges no entry: the nightly run does. A
    # mutant the allowlist names is not run there. Its sessions are told so, and each ends
    # before a test is collected and ends well, so that mutmut counts the mutant as one that
    # survived. The entry is held to the mutant's change as every entry is.
    skipping = ratchet is None
    config = write_config(root, None if everything else files)
    try:
        done = _mutmut_in(root, "run", *asked, stream=True, skip_allowlisted=skipping)
    finally:
        config.unlink(missing_ok=True)
    if done.returncode != 0:
        print(f"mutation: mutmut could not finish (exit {done.returncode})", file=sys.stderr)
        return 1

    mutants = read_results(root, asked, skip_allowlisted=skipping)
    first = _failed_under()
    # A mutant is asked for again only where an entry is at stake. A mutant an entry allows
    # that a test is said to have killed is asked for again, once: on a loaded machine a test
    # fails now and then under a mutant it cannot tell from the original, and one such failure
    # is to make the run refuse the entry. Killed again, the entry is refused; not killed
    # again, the entry stays. With no entry at stake a time-out counts as caught, as mutmut
    # counts it: the run is not to spend the time limit once more to learn whether the mutant
    # survives. The other ways of not settling are no verdict; and under an entry so is a
    # time-out, which refuses nothing.
    killed_once = {
        mutant.name for mutant in mutants if mutant.status == "killed" and mutant.name in entries
    }
    unsettled = {
        mutant.name: mutant.status
        for mutant in mutants
        if mutant.status in UNSETTLED and (mutant.name in entries or mutant.status != "timeout")
    }
    # What a test printed that failed under a mutant an entry allows is told at once, whatever
    # comes of asking for again: it is what is to be looked into before the entry goes.
    told = _told_of(killed_once, first, ALLOWED)
    _tell_of_failures(told)
    again: dict[str, list[Failure]] = {}
    if killed_once:
        after, still = _ask_again(
            root, None if everything else files, mutants, asked, killed_once, skipping
        )
        unsettled.update(still)
        again = _failed_under()
        asked_again = _told_of(killed_once, again, ASKED_AGAIN)
        _tell_of_failures(asked_again)
        told += asked_again
        mutants = after
    mutants = [
        replace(mutant, status=INCONCLUSIVE) if mutant.name in unsettled else mutant
        for mutant in mutants
    ]
    # What each mutant that fails the run changes, each one an entry names that the run made,
    # and each one still unsettled: the first to show and to offer the line for, the second to
    # hold to its entry, the third to report.
    made = {mutant.name for mutant in mutants}
    failing = [mutant for mutant in mutants if fails_the_run(mutant)]
    shown = {mutant.name for mutant in failing} | (entries.keys() & made) | unsettled.keys()
    changes = {
        name: _mutmut_in(root, "show", name, skip_allowlisted=skipping).stdout
        for name in sorted(shown)
    }
    refused = allowlist_problems(entries.values(), mutants, changes, asked, again)
    for name, why in refused.items():
        print(f"mutation: {ALLOWLIST}:{entries[name].line}: {name}: {why}")
    # An entry for a mutant that came to no verdict is not this run's to judge: it stays.
    for name, status in sorted(unsettled.items()):
        if name in entries:
            print(
                f"mutation: {ALLOWLIST}:{entries[name].line}: {name}: its tests did not "
                f"settle it ({status}); the entry stays"
            )
    # The gate on a change fails, as on a survivor, on more mutants with no verdict than a run
    # may leave. A nightly run's part is told of them and failed on none of them.
    unsettled_over = ratchet is None and len(unsettled) > unsettled_allowed(len(mutants))
    _tell_of_unsettled(unsettled, changes, len(mutants) if ratchet is None else None)
    # An entry whose mutant a test killed once, and not when asked for again, stays: told as a
    # warning of the run, with the test, since a test that fails so is the tests' to look into.
    # One under a mutant that came to no verdict stays too.
    for name in sorted(killed_once - refused.keys() - unsettled.keys()):
        once = [failure.test for failure in first.get(name, ())]
        said = (
            f"mutation: {ALLOWLIST}:{entries[name].line}: {name}: a test killed it once"
            + (f" ({', '.join(once)})" if once else "")
            + ", and not when asked for again: the entry stays"
        )
        print(said)
        print(f"::warning::{said}")
    # An entry that was refused lets nothing through: its mutant is one that survived.
    alive = [mutant for mutant in failing if mutant.name not in entries or mutant.name in refused]
    for mutant in alive:
        change = read_change(changes[mutant.name])
        print(f"{mutant.status}  {mutant.name}  {change.where}")
        print(change.diff)
    if alive:
        print(
            f"mutation: to let one through that is equivalent, add its line to {ALLOWLIST} "
            "with the reason:"
        )
        for mutant in alive:
            print(f"{mutant.name}@{fingerprint(read_change(changes[mutant.name]))}: ")
    kept = [mutant for mutant in failing if mutant.name in entries and mutant.name not in refused]
    found = Counter(mutant.status for mutant in mutants)
    print(f"mutation: {_summary(found, len(kept))}")
    if skipping and kept:
        print(
            f"mutation: {len(kept)} mutant(s) on the allowlist were not run: the nightly run "
            "judges them and their entries"
        )
    if ratchet is None:
        code = 1 if alive or refused or unsettled_over else 0
        if gate is not None:
            write_gate(
                GateResult(
                    shard=gate.shard,
                    of=gate.of,
                    files=tuple(files),
                    allowlisted=len(kept),
                    found=dict(found),
                    survivors=tuple(changes[mutant.name] for mutant in alive),
                    refused=tuple(
                        (entries[name].line, name, why) for name, why in sorted(refused.items())
                    ),
                    unsettled=tuple(changes[name] for name in sorted(unsettled)),
                    failures=told,
                    exit=code,
                ),
                gate.path,
            )
        return code
    return verdict(mutants, alive, refused, ratchet)


def margin(held: int) -> int:
    """How many survivors a part may leave over the ``held`` count of its baseline: two per
    cent of it, rounded up, and nothing on nothing."""
    return -(-held * MARGIN_PERCENT // 100)


def holds(baseline: Baseline, files: Sequence[str]) -> int:
    """What the baseline holds for a part: the survivors its run left of each of the files
    the part mutated, added up. A file it says nothing of has none."""
    return sum(baseline.survived.get(file, 0) for file in files)


def limit(baseline: Baseline, files: Sequence[str]) -> int:
    """What a part of the nightly run may leave alive and still pass: what the baseline
    holds for the files in it, and the margin on that."""
    return holds(baseline, files) + margin(holds(baseline, files))


def verdict(
    mutants: Sequence[Mutant],
    alive: Sequence[Mutant],
    refused: Mapping[str, str],
    ratchet: Ratchet,
) -> int:
    """What the ratchet says of one part: 0 when it left no more survivors than its baseline
    holds for the files in it and the margin on that, and refused no entry; 1 otherwise. What
    the part found is written for the whole run's check whatever the verdict is, the files it
    mutated with the rest: a part past its limit fails, the table is to say by how much, and the
    names which mutants moved."""
    found = ShardResult(
        ratchet.part,
        ratchet.parts,
        len(mutants),
        sum(mutant.status == "killed" for mutant in mutants),
        len(alive),
        tuple(sorted(mutant.name for mutant in alive)),
        tuple(ratchet.files),
    )
    if ratchet.result is not None:
        ratchet.result.write_text(json.dumps(asdict(found)) + "\n", encoding="utf-8")
    held = holds(ratchet.baseline, ratchet.files)
    # What the part may leave alive is asked of the check's own rule, so that the part's
    # verdict and the whole run's cannot be two rules.
    room = limit(ratchet.baseline, ratchet.files) - held
    over = found.survived - held
    said = f"mutation: ratchet: part {found.part} of {found.parts}: {found.survived} survived"
    if over > room:
        print(f"{said}, {over} more than the baseline of {held}, over its margin of {room}")
    elif over > 0:
        print(f"{said}, {over} more than the baseline of {held}, inside its margin of {room}")
    elif over == 0:
        print(f"{said}, as many as the baseline of {held}")
    else:
        print(
            f"{said}, {-over} fewer than the baseline of {held}: to lower it, lower what "
            f"{BASELINE} holds for the files of this part"
        )
    return 1 if refused or over > room else 0


@dataclass(frozen=True)
class Entry:
    """One line of the allowlist: a mutant's name, a fingerprint of the lines it changes,
    a reason, and the line it is on."""

    name: str
    fingerprint: str
    reason: str
    line: int


_ENTRY = re.compile(r"^(?P<name>\S+)@(?P<fingerprint>[0-9a-f]{8}): (?P<reason>\S.*)$")


def read_allowlist(text: str) -> dict[str, Entry]:
    """The allowlist by mutant name. Comments and blank lines are passed over. Any other
    line that is not ``<mutant>@<fingerprint>: <reason>`` fails the run, as does a mutant
    listed twice."""
    entries: dict[str, Entry] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENTRY.fullmatch(line)
        if match is None:
            raise MutationError(
                f"{ALLOWLIST}:{number}: expected `<mutant>@<fingerprint>: <reason>`, not {line!r}"
            )
        if match["name"] in entries:
            raise MutationError(f"{ALLOWLIST}:{number}: {match['name']} is listed twice")
        entries[match["name"]] = Entry(match["name"], match["fingerprint"], match["reason"], number)
    return entries


def fingerprint(change: Change) -> str:
    """Eight hex digits of the lines a mutant changes, as ``mutmut show`` gives them."""
    return hashlib.sha256(change.diff.encode("utf-8")).hexdigest()[:8]


def module_of(name: str) -> str | None:
    """The module a mutant's name is under: everything before the function it is a mutant
    of, whose part of the name starts with ``x_`` (``xǁ`` for a method), as mutmut writes
    it. ``None`` for a name no mutant has."""
    parts = name.split(".")
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].startswith(("x_", "xǁ")):
            return ".".join(parts[:index])
    return None


def _unneeded(tests: Sequence[str]) -> str:
    """Why an entry is refused for a mutant a test killed: so, and where the run saw any, which
    tests failed under it."""
    said = "it is killed now, so the entry is not needed"
    return f"{said}; the tests that failed under it: {', '.join(tests)}" if tests else said


def allowlist_problems(
    entries: Iterable[Entry],
    mutants: Sequence[Mutant],
    changes: Mapping[str, str],
    asked: Sequence[str] = (),
    failed: Mapping[str, Sequence[Failure]] | None = None,
) -> dict[str, str]:
    """The entries this run refuses, by the name of the mutant each is for and with why:
    it names no mutant the run made; its mutant changes other lines than it did when the
    entry was written; or its mutant no longer survives, so nothing is left to allow. Of a
    mutant a test killed, ``failed`` says which tests the run saw fail under it.

    ``changes`` is what ``mutmut show`` says of each mutant an entry names. An entry for a
    module the run mutated nothing in is another run's to judge: a pull request's run
    mutates the files it changed alone. So is, with ``asked``, an entry for a function the
    run was not asked for the mutants of."""
    made = {mutant.name: mutant for mutant in mutants}
    mutated = {module_of(mutant.name) for mutant in mutants}
    failed = failed or {}
    refused: dict[str, str] = {}
    for entry in entries:
        if module_of(entry.name) is not None and module_of(entry.name) not in mutated:
            continue
        if not _is_asked(entry.name, asked):
            continue
        mutant = made.get(entry.name)
        if mutant is None:
            refused[entry.name] = "no mutant of that name was made; the entry is stale"
            continue
        now = fingerprint(read_change(changes.get(entry.name, "")))
        if now != entry.fingerprint:
            refused[entry.name] = f"it changes other lines now ({entry.fingerprint}, not {now})"
        elif mutant.status in CAUGHT:
            refused[entry.name] = _unneeded(
                [failure.test for failure in failed.get(entry.name, ())]
            )
        elif mutant.status == UNTESTED:
            refused[entry.name] = "no test reaches it now, so the entry is not needed"
    return refused


@dataclass(frozen=True)
class Baseline:
    """What the baseline holds: the run its counts came from, how many parts the nightly run
    is cut into, and for each file under ``src/`` how many of its mutants survived that run,
    with their names where it has them. A part may leave what is held for the files in it,
    and the margin on that."""

    run: str
    parts: int
    survived: dict[str, int]
    names: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _whole(value: object) -> bool:
    """A whole number, as JSON has it. ``True`` is one to Python and not here."""
    return isinstance(value, int) and not isinstance(value, bool)


def _names(value: object, count: int, where: str) -> tuple[str, ...]:
    """The ``count`` survivors a file names, out of what it holds for them, with ``where``
    said first. Anything else is refused: the names are read to say which verdicts moved,
    and ones that are not the file's survivors would say so wrongly."""
    if not isinstance(value, list):
        raise MutationError(f"{where}names: {value!r} is not a list of names")
    for name in value:
        if not isinstance(name, str) or not name.strip():
            raise MutationError(f"{where}names: {name!r} is not a name")
    if len(value) != count:
        raise MutationError(f"{where}names: {len(value)} where {count} survived")
    if len(set(value)) != len(value):
        (twice,) = sorted({name for name in value if value.count(name) > 1})[:1]
        raise MutationError(f"{where}names: {twice!r} is named twice")
    return tuple(value)


def _source_file(value: object, where: str) -> str:
    """A file under ``src/``, as the baseline names the files it holds survivors for.
    Anything else is refused, and said: a part's number names no file, and the baseline was
    cut by a part's number before it was cut by file."""
    if (
        not isinstance(value, str)
        or not value.startswith(f"{SOURCE}/")
        or not value.endswith(".py")
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise MutationError(f"{where} {value!r} is not a file under {SOURCE}/")
    return value


def read_baseline(text: str) -> Baseline:
    """The baseline out of what ``mutmut-baseline.json`` holds: the run its counts came
    from, the number of parts the nightly run is cut into, for each file a count of the
    survivors of its mutants, and their names where the file has them, as many as it
    counts. Anything else is refused and said: the file is read once a night and by nothing
    else, so a broken one would pass for a baseline until then."""
    where = f"{BASELINE}:"
    try:
        held = json.loads(text)
    except json.JSONDecodeError as error:
        raise MutationError(f"{where} not JSON ({error.msg}, line {error.lineno})") from error
    if not isinstance(held, dict):
        raise MutationError(f"{where} not an object")
    for wanted in ("run", "parts", "survived"):
        if wanted not in held:
            raise MutationError(f"{where} it names no {wanted}")
    extra = sorted(set(held) - {"run", "parts", "survived", "names"})
    if extra:
        raise MutationError(f"{where} what is not wanted here: {', '.join(extra)}")
    run, parts, survived = held["run"], held["parts"], held["survived"]
    if not isinstance(run, str) or not run.strip():
        raise MutationError(f"{where} run: {run!r} does not name the run its counts came from")
    if not _whole(parts) or parts < 1:
        raise MutationError(f"{where} parts: {parts!r} is not a number of parts")
    if not isinstance(survived, dict):
        raise MutationError(f"{where} survived: {survived!r} is not an object")
    counts: dict[str, int] = {}
    for file, count in survived.items():
        _source_file(file, f"{where} survived:")
        if not _whole(count) or count < 0:
            raise MutationError(f"{BASELINE}: {file}: {count!r} is not a count")
        counts[file] = count
    if "names" not in held:
        return Baseline(run, parts, counts)
    named = held["names"]
    if not isinstance(named, dict):
        raise MutationError(f"{where} names: {named!r} is not an object")
    stray = sorted(file for file in named if file not in counts)
    if stray:
        raise MutationError(f"{where} it names survivors for {stray[0]!r}, where it holds no count")
    names: dict[str, tuple[str, ...]] = {}
    for file, count in counts.items():
        if file not in named:
            raise MutationError(f"{where} it names no survivors for {file}")
        names[file] = _names(named[file], count, f"{BASELINE}: {file}: ")
    return Baseline(run, parts, counts, names)


@dataclass(frozen=True)
class ShardResult:
    """What one part of a nightly run found, as the driver writes it for the whole run's
    check: which part, of how many, how many mutants, how many were killed and survived,
    the names of the survivors, which a result written before it could has none of, and the
    files the part mutated."""

    part: int
    parts: int
    mutants: int
    killed: int
    survived: int
    names: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ratchet:
    """The nightly run's hold on one part: the baseline, which part this is, where its
    result is written for the whole run's check, and the files the part mutates."""

    baseline: Baseline
    part: int
    parts: int
    result: Path | None
    files: tuple[str, ...]


def _files(value: object) -> tuple[str, ...]:
    """The files a part says it mutated, out of what its result holds for them. A result
    that names none, or names something else, is refused: a part is held to what the
    baseline holds for its files, and nothing else says which they are."""
    if not isinstance(value, list):
        raise MutationError(f"files: {value!r} is not a list of files")
    for name in value:
        if not isinstance(name, str) or not name.strip():
            raise MutationError(f"files: {name!r} is not a file")
    if not value:
        raise MutationError("it names no files")
    return tuple(value)


def read_result(text: str) -> ShardResult:
    """One part's result out of what its file holds: its counts, its survivors where it
    names them, and the files it mutated. Anything else is refused: a part's file that is
    not a result says nothing, and is not to pass for a verdict."""
    try:
        held = json.loads(text)
    except json.JSONDecodeError as error:
        raise MutationError(f"not JSON ({error.msg}, line {error.lineno})") from error
    if not isinstance(held, dict):
        raise MutationError("not an object")
    counts: dict[str, int] = {}
    for wanted in ("part", "parts", "mutants", "killed", "survived"):
        value = held.get(wanted)
        if value is None:
            raise MutationError(f"it names no {wanted}")
        if not _whole(value) or value < 0:
            raise MutationError(f"{wanted}: {value!r} is not a count")
        counts[wanted] = value
    extra = sorted(set(held) - set(counts) - {"names", "files"})
    if extra:
        raise MutationError(f"what is not wanted here: {', '.join(extra)}")
    if not 1 <= counts["part"] <= counts["parts"]:
        raise MutationError(f"part {counts['part']} of {counts['parts']} is not one of them")
    if "files" not in held:
        raise MutationError("it names no files")
    files = _files(held["files"])
    # A result written before a part named its survivors has none, and is read all the same:
    # its count is a verdict, its names are not compared.
    names = _names(held["names"], counts["survived"], "") if "names" in held else ()
    return ShardResult(
        counts["part"],
        counts["parts"],
        counts["mutants"],
        counts["killed"],
        counts["survived"],
        names,
        files,
    )


def _verdicts(baseline: Baseline, results: Sequence[ShardResult]) -> dict[int, ShardResult]:
    """The result that is a part's verdict, by part. A part that reported nothing, or more
    than once, or for a run of another number of parts, has none. Its number is within the
    baseline's parts without being asked: a result's number is within its own parts, as
    ``read_result`` reads it."""
    times = Counter(result.part for result in results)
    return {
        result.part: result
        for result in results
        if times[result.part] == 1 and result.parts == baseline.parts
    }


def _by_part(results: Sequence[ShardResult]) -> dict[int, ShardResult]:
    """The results by the part each says it is of."""
    return {result.part: result for result in results}


def check(baseline: Baseline, results: Sequence[ShardResult]) -> list[str]:
    """What is wrong with a nightly run, read against the baseline: a part that reported
    nothing, or more than once, or for a run of another number of parts, or left more
    survivors than its baseline holds for it and the margin on that; and a result for a part
    the baseline does not hold. Nothing back is a night that passed."""
    said: list[str] = []
    times = Counter(result.part for result in results)
    by_part = _by_part(results)
    for part in range(1, baseline.parts + 1):
        result = by_part.get(part)
        if result is None:
            said.append(
                f"part {part} of {baseline.parts} reported nothing: it was cancelled, ran out "
                "of time, or failed before it wrote a result"
            )
        elif times[part] > 1:
            # Which of them is the night's is not for the check to guess, by name or by order.
            how_often = "twice" if times[part] == 2 else f"{times[part]} times"
            said.append(
                f"part {part} of {baseline.parts} reported {how_often}: one result is to say "
                "what it found"
            )
        elif result.parts != baseline.parts:
            said.append(
                f"part {part} of {baseline.parts} reported as part {result.part} of "
                f"{result.parts}: the baseline is of {_parts(baseline.parts)}"
            )
        else:
            count = holds(baseline, result.files)
            if result.survived > limit(baseline, result.files):
                said.append(
                    f"part {part} of {baseline.parts}: {result.survived} survived, "
                    f"{result.survived - count} more than its baseline of {count}, over its "
                    f"margin of {margin(count)}"
                )
    said += [
        f"part {part} of {by_part[part].parts} reported, and the baseline is of "
        f"{_parts(baseline.parts)}"
        for part in sorted(by_part)
        if not 1 <= part <= baseline.parts
    ]
    return said


def _parts(count: int) -> str:
    """``1 part``, ``2 parts``."""
    return f"{count} part" if count == 1 else f"{count} parts"


def table(baseline: Baseline, results: Sequence[ShardResult]) -> str:
    """The night as a table: a row per part with what it found, what its baseline holds for
    the files in it, what it is allowed with the margin on that, and how far its survivors
    are from that. A part with no verdict of its own has a row that says so, and is summed
    with none: nothing says which files it had. The last row sums up the parts that
    reported, and says how many they are."""
    lines = [
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    held = _verdicts(baseline, results)
    found: list[ShardResult] = []
    for part in range(1, baseline.parts + 1):
        result = held.get(part)
        if result is None:
            lines.append(f"| {part} of {baseline.parts} | - | - | - | - | - | no result |")
            continue
        found.append(result)
        count = holds(baseline, result.files)
        lines.append(
            f"| {part} of {baseline.parts} | {result.mutants} | {result.killed} | "
            f"{result.survived} | {count} | {limit(baseline, result.files)} | "
            f"{result.survived - count} |"
        )
    mutants = sum(result.mutants for result in found)
    killed = sum(result.killed for result in found)
    survived = sum(result.survived for result in found)
    count = sum(holds(baseline, result.files) for result in found)
    in_all = sum(limit(baseline, result.files) for result in found)
    if len(found) < baseline.parts:
        who = f"the {len(found)} of {baseline.parts} parts that reported"
    else:
        who = "all"
    lines.append(
        f"| {who} | {mutants} | {killed} | {survived} | {count} | {in_all} | {survived - count} |"
    )
    return "\n".join(lines)


def moved(baseline: Baseline, results: Sequence[ShardResult]) -> str:
    """The mutants whose verdict is not the one the baseline's run gave them: those that
    survived this run and not the run the baseline was cut from, and those the other way
    round, each part's own: its files' survivors as the baseline names them, against the
    survivors it found. It begins with the blank line that ends the table before it, as
    a reader of the summary reads one. A paragraph says how many there are in all, and under
    it is a line for each part and each way a verdict went, the names in code spans: a name
    has two underscores in a row, which that reader would take for emphasis. A baseline
    that names no survivors has nothing to set against, and says so. So, by its part, does a
    result that names none; and a part with no verdict of its own is left out, as the table
    leaves it out."""
    if not baseline.names:
        return (
            "\n**Mutants whose verdict is not the baseline run's.** The baseline names no "
            "survivors, so the verdicts of this run are not compared with the run it was cut "
            "from.\n"
        )
    lines: list[str] = []
    in_all = 0
    for part, result in sorted(_verdicts(baseline, results).items()):
        if len(result.names) < result.survived:
            lines.append(
                f"- Part {part} of {baseline.parts} named no survivors, so its verdicts are "
                "not compared.\n"
            )
            continue
        was = set().union(*(baseline.names.get(file, ()) for file in result.files))
        now = set(result.names)
        this_run, that_run = sorted(now - was), sorted(was - now)
        in_all += len(this_run) + len(that_run)
        for way, named in (("this run only", this_run), ("the baseline's run only", that_run)):
            if named:
                lines.append(
                    f"- Part {part} of {baseline.parts}, {way}: "
                    + ", ".join(f"`{name}`" for name in named)
                    + "\n"
                )
    said = (
        f"**Mutants whose verdict is not the baseline run's: {in_all} in all.** *This run "
        "only* is a mutant that survived this run and not the run the baseline was cut from; "
        "*the baseline's run only*, one that survived there and not here.\n"
    )
    return "\n" + said + ("\n" + "".join(lines) if lines else "")


def fails_the_run(mutant: Mutant) -> bool:
    """Neither caught, nor unsettled, nor left without a test: a mutant that survived, or one
    the run never checked, which is not a pass either. One the tests did not settle fails no
    run, whatever way they did not: a time-out counts as caught, and the rest is reported and
    nothing more."""
    return mutant.status not in CAUGHT | UNSETTLED | {INCONCLUSIVE} and mutant.status != UNTESTED


def summary(mutants: Sequence[Mutant], allowed: int = 0) -> str:
    """The count of mutants under each status mutmut found (``_summary``)."""
    return _summary(Counter(mutant.status for mutant in mutants), allowed)


def _the_plan(count: int, why: str | None = None) -> int:
    """The plan as the workflow reads a step's output, lines of ``name=value``: the number of
    shards and the matrix of them, with why nothing is to be mutated when that is the plan, and
    nothing else on stdout. The matrix is an object with one key: GitHub starts a job a value of
    it, and for an array of objects it starts none."""
    print(f"shards={count}")
    print("matrix=" + json.dumps({"part": list(range(1, count + 1))}, separators=(",", ":")))
    if why is not None:
        print(f"why={why}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tools.mutation",
        description="Mutation testing on the source files a change touched, or on all of them.",
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--base", metavar="REF", help="mutate what HEAD changed since REF")
    scope.add_argument("--all", action="store_true", help="mutate every file under src/")
    scope.add_argument(
        "--files",
        metavar="FILE",
        nargs="+",
        help="mutate these files under src/ whole, whatever the change: a check by hand",
    )
    scope.add_argument(
        "--check",
        metavar="DIR",
        help="read what the parts of a nightly run wrote in DIR against --baseline: show the "
        "night, name the mutants whose verdict is not the baseline run's, and fail on a part "
        "over its baseline and margin, or without a result, and with --ended on a parts' job "
        "that did not end in success",
    )
    scope.add_argument(
        "--join",
        metavar="DIR",
        help="read what the shards of the gate on a change wrote under DIR, each artifact in a "
        "directory of its own: say what each found, and fail on a shard whose result is "
        "missing or not one, or that did not end with 0",
    )
    scope.add_argument(
        "--clean-temp",
        action="store_true",
        help="take away the temporary roots the sessions of a run left behind and exit: those "
        "of processes that are no more, and those a day old. Every run takes them away "
        "before it starts",
    )
    parser.add_argument(
        "--functions",
        action="store_true",
        help="with --base: mutate the functions the change touched in each file, and the whole "
        "of a file where the change cannot be put inside functions",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="with --base: mutate nothing; say how many shards the change is cut into by its "
        "functions, as a step's output for the workflow (shards=N and the matrix of them, and "
        "why=WHY with nothing to mutate), and what each shard holds",
    )
    parser.add_argument(
        "--shard",
        metavar="I/N",
        help="with --all, or with --base: mutate the part I of N that the files are cut into, "
        "each about as many mutants as the others; with --base a shard of the functions the "
        "change touched, or of the files where it cannot be put inside them",
    )
    parser.add_argument(
        "--baseline",
        metavar="FILE",
        help="with --all and --shard, or with --check: the file that says how many mutants "
        "of each file under src/ survived the run it was cut from, and their names. Nothing "
        "writes it: to lower a count is a pull request",
    )
    parser.add_argument(
        "--result", metavar="FILE", help="with --shard: where to write what this shard found"
    )
    parser.add_argument(
        "--shards",
        metavar="N",
        help="with --join: how many shards the plan cut, as the workflow has it",
    )
    parser.add_argument(
        "--ended",
        metavar="PLAN,SHARDS",
        help="with --join: how the plan's job and the shards' ended, as GitHub reports them "
        "to the workflow: success, failure, cancelled or skipped; with --check: how the "
        "parts' job ended, one of those",
    )
    args = parser.parse_args(argv)
    if args.clean_temp:
        try:
            print(f"mutation: removed {_sweep()} temporary root(s) left behind")
        except MutationError as error:
            print(f"mutation: {error}", file=sys.stderr)
            return 1
        return 0
    if args.files and (args.functions or args.plan or args.shard or args.baseline):
        parser.error(
            "--files is for a check by hand: it is given no --functions, --plan, --shard or "
            "--baseline"
        )
    part: tuple[int, int] | None = None
    if args.shard:
        found = re.fullmatch(r"(\d+)/(\d+)", args.shard)
        if found is None or not 1 <= int(found[1]) <= int(found[2]) or not (args.base or args.all):
            parser.error("--shard takes I/N, 1 <= I <= N, and is for --base or --all")
        part = (int(found[1]), int(found[2]))
    if args.functions and not args.base:
        parser.error("--functions is for --base: the functions a change touched")
    if args.plan and (not args.base or part is not None):
        parser.error("--plan is for --base alone: it cuts the change and mutates nothing")
    if args.join is not None:
        if args.shards is None or args.ended is None:
            parser.error(
                "--join needs --shards and --ended: the shards the plan cut, and how the jobs ended"
            )
        if args.baseline or args.functions:
            parser.error("--join is given no --functions and no --baseline: it reads results")
        ended = args.ended.split(",")
        if len(ended) != 2 or any(how not in _ENDED for how in ended):
            parser.error(
                "--ended takes how the plan's job and the shards' ended, as `plan,shards`: "
                "success, failure, cancelled or skipped"
            )
        # The plan says no number when its job ended before it could: there is nothing to
        # read then, and the reading says so.
        shards = int(args.shards) if args.shards.isdecimal() else None
        return join(Path(args.join), shards, ended)
    if args.shards is not None:
        parser.error("--shards and --ended are for --join")
    ended = None
    if args.ended is not None:
        if args.check is None:
            parser.error("--shards and --ended are for --join")
        if args.ended not in _ENDED:
            parser.error(
                "--ended takes how the parts' job ended: success, failure, cancelled or skipped"
            )
        ended = args.ended
    if args.check is not None:
        if not args.baseline:
            parser.error("--check needs --baseline: the file the parts were held to")
        if args.result:
            parser.error("--result is for --shard: a shard writes what it found")
        baseline = _baseline_in(args.baseline)
        return 1 if baseline is None else _check(Path(args.check), baseline, ended)
    if args.baseline and not part:
        parser.error("--baseline is for --all with --shard, or for --check")
    if args.result and not part:
        parser.error("--result is for --shard")
    ratchet = None
    functions: dict[str, tuple[str, ...] | None] | None = None
    shares: list[Unit] = []  # of the gate on a change: the functions its shard holds a share of
    gate: Gate | None = None
    if args.baseline and part is not None:
        baseline = _baseline_in(args.baseline)
        if baseline is None:
            return 1
        if baseline.parts != part[1]:
            print(
                f"mutation: the baseline is of {_parts(baseline.parts)}, and this run is of "
                f"{part[1]}",
                file=sys.stderr,
            )
            return 1
        result = _result_in(args.result) if args.result else None
        if args.result and result is None:
            return 1
        ratchet = Ratchet(baseline, part[0], part[1], result, ())
    elif part is not None and args.result:
        # A shard of the gate on a change. Asked of the disk before anything is mutated, as a
        # part of the nightly run's result is.
        result = _result_in(args.result)
        if result is None:
            return 1
        gate = Gate(part[0], part[1], result)
    root = Path.cwd()
    no_function = (
        f"no function in the files under {SOURCE}/"
        if not args.functions
        else f"no function the change touched under {SOURCE}/ that mutmut makes a mutant of"
    )

    def nothing(why: str) -> int:
        """A run with nothing to mutate passes, and says why: a plan in the words the workflow
        reads, with no shard and with why."""
        if not args.plan:
            return _nothing_to_mutate(ratchet, why)
        print(f"mutation: nothing to mutate: {why}", file=sys.stderr)
        return _the_plan(0, why)

    try:
        if args.files:
            # Named files are held to the gate, and not passed over as if they had passed.
            outside = [name for name in args.files if not name.startswith(f"{SOURCE}/")]
            if outside:
                raise MutationError(f"{outside[0]}: not under {SOURCE}/")
            asked_for = sorted(set(args.files))
            files = with_something_to_mutate(root, asked_for)
            bare = sorted(set(asked_for) - set(files))
            if bare:
                raise MutationError(f"{bare[0]}: no function to mutate")
        else:
            files = every_file(root) if args.all else changed_files(root, args.base)
            if not files:
                return nothing(f"no file under {SOURCE}/ changed since {args.base}")
            files = with_something_to_mutate(root, files)
        if args.functions:
            # Only what a change put inside functions, and of it what mutmut makes mutants of.
            selected = changed_functions(root, args.base)
            files = [name for name in files if name in selected]
            functions = {name: selected[name] for name in files}
        if args.plan and not files:
            # A plan of nothing says why, as a run of it would below.
            return nothing(no_function)
        if args.plan:
            count, parts = plan(root, files, functions)
            units = [unit for held in parts for unit in held]
            made = sum(unit.mutants for unit in units)
            print(
                f"mutation: {made} mutants in {len(units)} unit(s), on {count} shard(s)",
                file=sys.stderr,
            )
            for index, held in enumerate(parts, 1):
                named = ", ".join(_named(unit) for unit in held)
                print(
                    f"mutation: shard {index} of {count}: "
                    f"{sum(unit.mutants for unit in held)} mutants: {named}",
                    file=sys.stderr,
                )
            return _the_plan(count)
        if part is not None:
            if args.all:
                files = shard(root, files, *part)
            else:
                mine = cut(units_of(root, files, functions), part[1])[part[0] - 1]
                if not mine:
                    raise MutationError(
                        f"shard {part[0]} of {part[1]} has nothing to mutate: the change has "
                        "fewer mutants than shards"
                    )
                # Asked for the mutants of its functions alone, a file mutated whole as one cut
                # to functions: the same mutants, and only this shard's share. A function cut
                # across shards is asked for by name, for the mutants of this shard's share.
                files = sorted({unit.file for unit in mine})
                functions = {
                    name: tuple(
                        sorted(
                            unit.function
                            for unit in mine
                            if unit.file == name and unit.function and unit.of is None
                        )
                    )
                    for name in files
                }
                shares = [unit for unit in mine if unit.of is not None]
            # The shard's files are known once it is cut out, and the baseline is read before.
            if ratchet is not None:
                ratchet = replace(ratchet, files=tuple(files))
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
        return 1
    if not files:
        return nothing(no_function)
    try:
        return run(
            root,
            files,
            everything=args.all and part is None,
            ratchet=ratchet,
            functions=functions,
            shares=shares,
            gate=gate,
        )
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
        return 1


def _result_in(name: str) -> Path | None:
    """Where the part is to write its result, or nothing, with what is wrong said. Asked
    of the disk before anything is mutated: a part is hours of work, and is not to find
    out at the end that its result cannot be written."""
    path = Path(name)
    try:
        if not path.parent.is_dir():
            print(
                f"mutation: cannot write the result {name!r}: no directory {str(path.parent)!r}",
                file=sys.stderr,
            )
            return None
        if path.is_dir():
            print(
                f"mutation: cannot write the result {name!r}: it is a directory",
                file=sys.stderr,
            )
            return None
        # Asked of the file when there is one to be written over, and of its directory when
        # not.
        if not os.access(path if path.exists() else path.parent, os.W_OK):
            print(f"mutation: cannot write the result {name!r}: no permission", file=sys.stderr)
            return None
    except OSError as error:
        # A directory with no leave to look inside it refuses the question itself.
        print(
            f"mutation: cannot write the result {name!r}: no permission ({error})",
            file=sys.stderr,
        )
        return None
    return path


def _baseline_in(name: str) -> Baseline | None:
    """The baseline in the file, or nothing, with what is wrong with it said: a run that
    cannot read the baseline is not held by it, and is not to pass as if it were."""
    try:
        return read_baseline(Path(name).read_text(encoding="utf-8"))
    except UnicodeDecodeError as error:
        print(f"mutation: cannot read the baseline {name!r}: not text ({error})", file=sys.stderr)
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
    except OSError as error:
        print(f"mutation: cannot read the baseline {name!r}: {error}", file=sys.stderr)
    return None


def _check(where: Path, baseline: Baseline, ended: str | None = None) -> int:
    """The whole nightly run: the table of it, and what is wrong with it, if anything is.
    Every part's file is read, so that all that is wrong is said in the one run. ``ended``
    is how the parts' job ended, when the workflow said: a part fails on more than a result
    tells, an entry of the allowlist it refused for one, and the night fails with it."""
    problems: list[str] = []
    if ended is not None and ended != "success":
        problems.append(f"the parts' job ended {ended}: what a part said is in its log")
    results: list[ShardResult] = []
    for path in sorted(where.glob("*.json")):
        try:
            results.append(read_result(path.read_text(encoding="utf-8")))
        except UnicodeDecodeError as error:
            problems.append(f"{path}: not text ({error})")
        except (MutationError, OSError) as error:
            problems.append(f"{path}: {error}")
    problems += check(baseline, results)
    print(table(baseline, results))
    # The whole of the night is said before what is wrong with it: a part over its line
    # does not hide which mutants moved.
    print(moved(baseline, results), end="")
    for problem in problems:
        print(f"mutation: {problem}", file=sys.stderr)
    return 1 if problems else 0


def _nothing_to_mutate(ratchet: Ratchet | None, why: str) -> int:
    """A run with nothing to mutate passes, and says why. Not a part of the nightly run:
    the run is cut into parts for each of them to mutate something, and a part that finds
    nothing is no verdict on the files it should have had, so it is not to pass as if it
    had killed them. It says that, and not why the part is empty, which is another part's
    doing."""
    if ratchet is None:
        print(f"mutation: nothing to mutate: {why}")
        return 0
    print(
        f"mutation: ratchet: part {ratchet.part} of {ratchet.parts} has nothing to mutate",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
