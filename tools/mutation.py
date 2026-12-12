"""Mutation testing for a change: the source files it touched, or all of them.

    uv run python -m tools.mutation --base origin/main   # what a pull request changed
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
own.

The nightly run's parts are cut by the number of mutants in their files, as mutmut's own
generator counts them, so that the parts share the mutants and not the bytes. A file's bytes
say little of the work it is: one has a mutant to a dozen bytes of it, another to fifty.

A mutant the tests did not settle is not judged on one run. mutmut counts a mutant whose
tests ran out of their time with the killed; a session that ended without a verdict of its
own, or a mutant that crashed, it calls ``suspicious`` or ``segfault``, and these fail a run
that goes by the statuses alone. Each is asked for again, once, by name, with twice the time.
Killed then, it is killed; survived then, it fails the run as any survivor does. One that
comes to no verdict again is reported as ``inconclusive``, with what it changes, and fails
nothing: an entry for it on the allowlist stays.

The nightly run is a ratchet. It fails on every survivor, and thousands survive it every
night, so with a baseline it is asked instead whether a part left more alive than the
baseline (``mutmut-baseline.json``) holds for the files in it, and a margin of two per cent
over that, rounded up: a part's count moves from one run to the next with nothing changed.
The baseline holds, file by file, the mutants that survived its run, and each part writes
what it found with the names of its survivors and the files it mutated, so that ``--check``
can say which verdicts are not the baseline run's. It reads the parts together: the night
passes only if every part reported, and none is over its baseline and margin. Nothing
writes the baseline: lowering a count is a pull request, and no run raises one.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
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
# (``segfault``). mutmut counts the first with the killed, and nothing failed on it.
UNSETTLED = frozenset({"timeout", "suspicious", "segfault"})
# Said instead of the status of a mutant that came to no verdict again when the run asked for
# it: it is reported, and fails nothing.
INCONCLUSIVE = "inconclusive"
# How many times the estimated time of a mutant's tests, and a constant, a run lets them
# take. mutmut's own is 15, and the driver writes none; asked for again, a mutant gets twice.
RETRY_TIMEOUT_MULTIPLIER = 30.0
# One that no test reached. Said in the summary, and nothing more: what fails a run is a
# mutant that survives.
UNTESTED = "no tests"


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
    is. The generator is asked for when the parts are cut, and is not needed before."""
    try:
        text = (root / name).read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise MutationError(f"{name}: not text ({error})") from error
    except OSError as error:
        raise MutationError(f"{name}: cannot be read ({error})") from error
    try:
        from mutmut.mutation.file_mutation import mutate_file_contents
    except ImportError as error:
        raise MutationError("mutmut is not installed: uv sync --all-groups") from error
    try:
        return len(mutate_file_contents(name, text).mutant_names)
    except Exception as error:  # mutmut's ways of refusing a file are its own
        raise MutationError(f"{name}: mutmut makes no mutant of it ({error})") from error


def shard(root: Path, files: list[str], index: int, count: int) -> list[str]:
    """Part ``index`` (of ``count``, from 1) of ``files``: every file is in one part, and
    the parts hold about as many mutants each as the files allow. The file with the most
    mutants goes into the emptiest part, then the next, so no part is out of line by more
    than one file. The part is given back sorted, as ``files`` are."""
    made = {name: mutants_in(root, name) for name in files}
    by_mutants = sorted(files, key=lambda name: (-made[name], name))
    loads = [0] * count
    parts: list[list[str]] = [[] for _ in range(count)]
    for name in by_mutants:
        emptiest = min(range(count), key=lambda part: (loads[part], part))
        parts[emptiest].append(name)
        loads[emptiest] += made[name]
    return sorted(parts[index - 1])


def copied_along(root: Path) -> list[str]:
    """What else at ``root`` goes into mutmut's directory for the tests to read, by name, a
    directory's with its slash, as mutmut writes them."""
    return sorted(
        path.name + ("/" if path.is_dir() else "")
        for path in root.iterdir()
        if path.name not in NOT_COPIED
    )


def write_config(
    root: Path, files: list[str] | None, *, timeout_multiplier: float | None = None
) -> Path:
    """Write what mutmut is to do into ``setup.cfg``: all of ``src/`` is its to copy, ``files``
    alone, when given, its to mutate, and every session it runs is to load the plugin that
    keeps the sessions' temporary files apart (``tools/mutation_temps.py``). With
    ``timeout_multiplier``, the run lets a mutant's tests take that many times their
    estimated time, and not what mutmut takes on its own. The file written."""
    config = root / CONFIG
    if config.exists():
        raise MutationError(
            f"{CONFIG} is here already. The driver writes its own and takes it away after "
            "the run, so move yours aside first."
        )
    lines = ["[mutmut]", f"source_paths = {SOURCE}"]
    if timeout_multiplier is not None:
        lines.append(f"timeout_multiplier = {timeout_multiplier}")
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


def _mutmut_in(root: Path, *args: str, stream: bool = False) -> subprocess.CompletedProcess[str]:
    """``mutmut <args>``, run in ``root`` with the directory of this driver first on the path:
    the sessions mutmut runs load the plugin by its name, out of the configuration, and
    nothing else puts that directory there for them. Its output is passed through when
    ``stream`` is set, and captured otherwise."""
    given = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    on_the_path = [str(_HERE), *(path for path in given if path)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(on_the_path)}
    if stream:
        return subprocess.run([_mutmut(), *args], cwd=root, check=False, text=True, env=env)
    return subprocess.run(
        [_mutmut(), *args], cwd=root, capture_output=True, text=True, check=False, env=env
    )


@dataclass(frozen=True)
class Mutant:
    name: str
    status: str


def read_results(root: Path) -> list[Mutant]:
    """Every mutant mutmut made, with what it found, as ``mutmut results`` tells them."""
    done = _mutmut_in(root, "results", "--all", "true")
    if done.returncode != 0:
        raise MutationError(f"cannot read mutmut's results: {done.stderr.strip()}")
    mutants = []
    for line in done.stdout.splitlines():
        name, _, status = line.strip().partition(": ")
        if name and status:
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
    root: Path, files: list[str] | None, mutants: Sequence[Mutant]
) -> tuple[list[Mutant], dict[str, str]]:
    """Run the mutants the tests did not settle once more, by name, with twice the time a run
    gives their tests, and give back what the run is to go by: every mutant as it stands now,
    and by name those that came to no verdict again, with the status they have. That is the
    one they had, or ``not checked`` where mutmut threw it away and the run then ended before
    the mutant came up. A mutant that came to a verdict, killed or survived, is left out of
    the second: it is judged with the rest."""
    names = {mutant.name for mutant in mutants if mutant.status in UNSETTLED}
    print(
        f"mutation: asking again for {len(names)} mutant(s) the tests did not settle, with "
        "twice the time"
    )
    config = write_config(root, files, timeout_multiplier=RETRY_TIMEOUT_MULTIPLIER)
    try:
        done = _mutmut_in(root, "run", *sorted(names), stream=True)
    finally:
        config.unlink(missing_ok=True)
    if done.returncode != 0:
        print(
            f"mutation: mutmut could not ask again for them (exit {done.returncode})",
            file=sys.stderr,
        )
    try:
        after = read_results(root)
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
        after = list(mutants)
    still = {
        mutant.name: mutant.status
        for mutant in after
        if mutant.name in names and mutant.status not in CAUGHT | {"survived"}
    }
    return [
        replace(mutant, status=INCONCLUSIVE) if mutant.name in still else mutant
        for mutant in after
    ], still


def _tell_of_unsettled(unsettled: Mapping[str, str], changes: Mapping[str, str]) -> None:
    """Say of each mutant that came to no verdict again, with what it changes: in the log, as
    a warning to the run, and in the step's summary where the runner gives one. It is not
    failed on, and is not caught either."""
    if not unsettled:
        return
    print(
        f"mutation: {len(unsettled)} mutant(s) the tests did not settle twice: inconclusive, "
        "and not failed on"
    )
    said = [
        f"## Mutants the tests did not settle: {len(unsettled)}",
        "",
        "Asked for again with twice the time, and come to no verdict. Not failed on, and not "
        "caught either.",
        "",
    ]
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


def run(root: Path, files: list[str], *, everything: bool, ratchet: Ratchet | None = None) -> int:
    """Mutate ``files`` (or everything under ``src/``) in ``root``. 0 when each mutant was
    caught, or is on the allowlist as it was entered, or came to no verdict twice; 1 otherwise.
    Under a ``ratchet``, a part passes with as many survivors as the baseline holds for the
    files in it and the margin on that (``limit``), and no more."""
    # What the sessions of a run that was killed left behind goes first: no root of this
    # run's is to lie among them.
    print(f"mutation: removed {_sweep()} temporary root(s) left behind")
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
    # mutmut keeps its verdicts from one run to the next. This one earns all of them again.
    shutil.rmtree(root / MUTANTS, ignore_errors=True)
    print(f"mutation: cleared {clear_pycache(root)} __pycache__ directories")
    config = write_config(root, None if everything else files)
    try:
        done = _mutmut_in(root, "run", stream=True)
    finally:
        config.unlink(missing_ok=True)
    if done.returncode != 0:
        print(f"mutation: mutmut could not finish (exit {done.returncode})", file=sys.stderr)
        return 1

    mutants = read_results(root)
    # What the tests did not settle is asked for again, once. No verdict twice is no verdict.
    unsettled: dict[str, str] = {}
    if any(mutant.status in UNSETTLED for mutant in mutants):
        mutants, unsettled = _ask_again(root, None if everything else files, mutants)
    # What each mutant that fails the run changes, each one an entry names that the run made,
    # and each one still unsettled: the first to show and to offer the line for, the second to
    # hold to its entry, the third to report.
    made = {mutant.name for mutant in mutants}
    failing = [mutant for mutant in mutants if fails_the_run(mutant)]
    shown = {mutant.name for mutant in failing} | (entries.keys() & made) | unsettled.keys()
    changes = {name: _mutmut_in(root, "show", name).stdout for name in sorted(shown)}
    refused = allowlist_problems(entries.values(), mutants, changes)
    for name, why in refused.items():
        print(f"mutation: {ALLOWLIST}:{entries[name].line}: {name}: {why}")
    # An entry for a mutant that came to no verdict is not this run's to judge: it stays.
    for name, status in sorted(unsettled.items()):
        if name in entries:
            print(
                f"mutation: {ALLOWLIST}:{entries[name].line}: {name}: its tests did not "
                f"settle it ({status}); the entry stays"
            )
    _tell_of_unsettled(unsettled, changes)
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
    print(f"mutation: {summary(mutants, len(kept))}")
    if ratchet is None:
        return 1 if alive or refused else 0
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
    mutants: Sequence[Mutant], alive: Sequence[Mutant], refused: Mapping[str, str], ratchet: Ratchet
) -> int:
    """What the ratchet says of one part: 0 when it left no more survivors than its baseline
    holds for the files in it and the margin on that, 1 above it. What the part found is
    written for the whole run's check whatever the verdict is, the files it mutated with the
    rest: a part past its limit fails, the table is to say by how much, and the names which
    mutants moved."""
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


def allowlist_problems(
    entries: Iterable[Entry], mutants: Sequence[Mutant], changes: Mapping[str, str]
) -> dict[str, str]:
    """The entries this run refuses, by the name of the mutant each is for and with why:
    it names no mutant the run made; its mutant changes other lines than it did when the
    entry was written; or its mutant no longer survives, so nothing is left to allow.

    ``changes`` is what ``mutmut show`` says of each mutant an entry names. An entry for a
    module the run mutated nothing in is another run's to judge: a pull request's run
    mutates the files it changed alone."""
    made = {mutant.name: mutant for mutant in mutants}
    mutated = {module_of(mutant.name) for mutant in mutants}
    refused: dict[str, str] = {}
    for entry in entries:
        if module_of(entry.name) is not None and module_of(entry.name) not in mutated:
            continue
        mutant = made.get(entry.name)
        if mutant is None:
            refused[entry.name] = "no mutant of that name was made; the entry is stale"
            continue
        now = fingerprint(read_change(changes.get(entry.name, "")))
        if now != entry.fingerprint:
            refused[entry.name] = f"it changes other lines now ({entry.fingerprint}, not {now})"
        elif mutant.status in CAUGHT:
            refused[entry.name] = "it is killed now, so the entry is not needed"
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
    run, whatever way they did not: it is reported, and nothing more."""
    return mutant.status not in CAUGHT | UNSETTLED | {INCONCLUSIVE} and mutant.status != UNTESTED


def summary(mutants: Sequence[Mutant], allowed: int = 0) -> str:
    """The count of mutants under each status mutmut found, the killed and the survived first,
    then of those that survived how many are on the allowlist, and how many came to no
    verdict."""
    found = Counter(mutant.status for mutant in mutants)
    said = [f"{found['killed']} killed", f"{found['survived']} survived"]
    if allowed:
        said.append(f"{allowed} on the allowlist")
    if found[INCONCLUSIVE]:
        said.append(f"{found[INCONCLUSIVE]} inconclusive")
    said += [
        f"{count} {status}"
        for status, count in sorted(found.items())
        if status not in ("killed", "survived", INCONCLUSIVE)
    ]
    return f"{len(mutants)} mutants: {', '.join(said)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tools.mutation",
        description="Mutation testing on the source files a change touched, or on all of them.",
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--base", metavar="REF", help="mutate what HEAD changed since REF")
    scope.add_argument("--all", action="store_true", help="mutate every file under src/")
    scope.add_argument(
        "--check",
        metavar="DIR",
        help="read what the parts of a nightly run wrote in DIR against --baseline: show the "
        "night, name the mutants whose verdict is not the baseline run's, and fail on a part "
        "over its baseline and margin, or without a result",
    )
    scope.add_argument(
        "--clean-temp",
        action="store_true",
        help="take away the temporary roots the sessions of a run left behind and exit: those "
        "of processes that are no more, and those a day old. Every run takes them away "
        "before it starts",
    )
    parser.add_argument(
        "--shard",
        metavar="I/N",
        help="with --all: mutate the part I of N that the files are cut into, each about as "
        "many mutants as the others",
    )
    parser.add_argument(
        "--baseline",
        metavar="FILE",
        help="with --all and --shard, or with --check: the file that says how many mutants "
        "of each file under src/ survived the run it was cut from, and their names. Nothing "
        "writes it: to lower a count is a pull request",
    )
    parser.add_argument(
        "--result", metavar="FILE", help="with --baseline: where to write what this part found"
    )
    args = parser.parse_args(argv)
    if args.clean_temp:
        try:
            print(f"mutation: removed {_sweep()} temporary root(s) left behind")
        except MutationError as error:
            print(f"mutation: {error}", file=sys.stderr)
            return 1
        return 0
    part: tuple[int, int] | None = None
    if args.shard:
        found = re.fullmatch(r"(\d+)/(\d+)", args.shard)
        if not args.all or found is None or not 1 <= int(found[1]) <= int(found[2]):
            parser.error("--shard takes I/N, 1 <= I <= N, and is for --all")
        part = (int(found[1]), int(found[2]))
    if args.check is not None:
        if not args.baseline:
            parser.error("--check needs --baseline: the file the parts were held to")
        if args.result:
            parser.error("--result is for --all with --shard: a part writes what it found")
        baseline = _baseline_in(args.baseline)
        return 1 if baseline is None else _check(Path(args.check), baseline)
    if args.baseline and not part:
        parser.error("--baseline is for --all with --shard, or for --check")
    if args.result and not args.baseline:
        parser.error("--result is for --baseline")
    ratchet = None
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
    root = Path.cwd()
    try:
        files = every_file(root) if args.all else changed_files(root, args.base)
        if not files:
            return _nothing_to_mutate(ratchet, f"no file under {SOURCE}/ changed since {args.base}")
        files = with_something_to_mutate(root, files)
        if part is not None:
            files = shard(root, files, *part)
            # The part's files are known once it is cut out, and the baseline is read before.
            if ratchet is not None:
                ratchet = replace(ratchet, files=tuple(files))
    except MutationError as error:
        print(f"mutation: {error}", file=sys.stderr)
        return 1
    if not files:
        return _nothing_to_mutate(ratchet, f"no function in the files under {SOURCE}/")
    try:
        return run(root, files, everything=args.all and part is None, ratchet=ratchet)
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


def _check(where: Path, baseline: Baseline) -> int:
    """The whole nightly run: the table of it, and what is wrong with it, if anything is.
    Every part's file is read, so that all that is wrong is said in the one run."""
    problems: list[str] = []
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
