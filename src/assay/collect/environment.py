"""The Dockerfile environment (E2, COLLECTOR 5.4): the recipe lint and the staged build.

A source may name ``environment.dockerfile`` — a reviewed Dockerfile kept beside the
config — instead of a prebuilt ``environment.image``. Before anything is built, the
recipe is read and linted statically. The lint is a cheap advisory check over the
Dockerfile text: it refuses a recipe that leaves the base image unpinned or installs an
unpinned Python requirement, and it *warns* — a finding of severity ``warning`` the run
prints and proceeds past — on instructions that fetch from the network at build time,
where a fetch could pull in anything, the tests included. Every refusal is a
:class:`DockerfileFinding` and all of them are reported together, in line order: the
build never starts while one stands.

The leak a static rule could only chase through Docker's spellings is closed at the
root instead: :func:`build_recipe` never builds from the recipe's own directory. It
copies the context into a temporary directory (:func:`staged_context`) minus every test
path — a test-named directory at any depth, every file :func:`assay.collect.paths.
is_test_path` calls a test path (the default matcher and, beside it, the source's own
``test_paths`` globs), and the caller's explicit ``exclude`` entries — and
hands docker the staged copy of both the context and the recipe text, so whatever a
``COPY`` spells, there is no test path in the context for it to name. Symlinks are
never copied and never followed: nothing outside the context is ever read. The staged
Dockerfile is written from the linted bytes, so the lint and the build see the same
recipe with no re-read of a file that may have changed in between.

The resolved recipe is returned with the ``sha256:`` digest of its text — the content
reference a task record carries as ``dockerfile_ref``, so the recipe a record was built
from is pinned as immutably as the image built from it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from assay.collect.image_cache import ImageCache, image_key
from assay.collect.journal import RunJournal
from assay.collect.locks import lock_digest
from assay.collect.paths import is_test_path
from assay.collect.validation import RunnerInstallError
from assay.config.errors import ConfigError
from assay.config.schema import SourceConfig
from assay.docker import (
    ProcessRunner,
    build_image,
    freeze_output,
    image_present,
    overlay_install,
    subprocess_runner,
)

__all__ = [
    "DockerfileFinding",
    "OverlayRejected",
    "Recipe",
    "build_recipe",
    "context_digest",
    "install_overlay",
    "lint_dockerfile",
    "linted_dockerfile",
    "staged_context",
    "staged_recipe",
]

# Rules as the findings name them: the base-image rule, the pip rule and the network
# advisory — plus the severity a warning is typed with. The six languages' install
# rules are defined and answered in collect/pins.py; their ids are re-exported here
# beside these, so every caller names the rules from this module.
UNPINNED_BASE = "unpinned_base"
UNPINNED_PIP = "unpinned_pip"
NETWORK_FETCH = "network_fetch"
WARNING = "warning"
from assay.collect.pins import (  # noqa: E402, I001  (beside the rule ids it names)
    UNLOCKED_CARGO_BUILD as UNLOCKED_CARGO_BUILD,
    UNLOCKED_DOTNET_RESTORE as UNLOCKED_DOTNET_RESTORE,
    UNLOCKED_NPM_INSTALL as UNLOCKED_NPM_INSTALL,
    UNPINNED_CARGO as UNPINNED_CARGO,
    UNPINNED_DOTNET as UNPINNED_DOTNET,
    UNPINNED_GO as UNPINNED_GO,
    UNPINNED_GRADLE as UNPINNED_GRADLE,
    UNPINNED_MAVEN as UNPINNED_MAVEN,
    UNPINNED_NPM as UNPINNED_NPM,
    pin_findings as pin_findings,
)

# A digest-pinned image reference: ``name@sha256:<64 hex digits>`` or the bare digest —
# the same shape ``assay.docker`` pins ``environment.image`` by.
_PINNED = re.compile(r"(?:.+@)?(sha256:[0-9a-f]{64})")
_WORD = re.compile(r"(\S+)\s*(.*)$")
# An install command, in every spelling: ``pip``/``pip3`` or ``python[3] -m pip``,
# anywhere in a RUN — after ``&&``, inside ``sh -c``, under ``sudo``. Case-sensitive:
# only a lowercase ``pip`` is the command an image build would run.
_PIP_INSTALL = re.compile(r"(?<![\w-])(?:python3?\s+-m\s+)?pip3?\s+install\b")
# A command boundary: the install's arguments end where the next command begins.
_COMMAND_BOUNDARY = re.compile(r"&&|\|\||[;&|)]")
# An exactly pinned requirement: ``name==version`` with a digit-led version and no
# wildcard — ``name[extras]==1.2.3`` included. Anything else a bare word could name
# (>=, ~=, a path, a URL, VCS) is not a version pin.
_PINNED_REQUIREMENT = re.compile(r"[A-Za-z0-9][\w.\-]*(?:\[[^\]]*\])?==[0-9][\w.+\-]*")
# A network fetch inside a ``RUN``: the tool invoked at a command position — the start
# of the line or right after a boundary character (``;``, ``&``, ``|``, a quote) — not,
# say, an ``apt-get install curl`` argument. Case-sensitive: a lowercase tool is what a
# shell would run.
_FETCH = re.compile(r"(?:\A|[;&|\"'])\s*(git\s+clone|curl|wget)\b")
# A URL an ``ADD`` fetches at build time: an http(s), git or ssh URL, or git's
# ``git@host:path`` spelling.
_URL = re.compile(r"(?:(?:https?|ssh|git)://|git@)")
# The directory names the test gate keys on: every file under one of these is a test
# path, so a directory so named goes from the staged copy whole.
_TEST_DIR_NAMES = frozenset(("test", "tests", "testing", "e2e"))
# Flags whose value is the next token: a file name, a URL, an index — never a package.
# A value written as ``--flag=value`` consumes nothing.
_VALUE_FLAGS = frozenset(
    {
        "-c",
        "--constraint",
        "-e",
        "--editable",
        "-f",
        "--find-links",
        "-i",
        "--index-url",
        "--extra-index-url",
        "--implementation",
        "--no-binary",
        "--only-binary",
        "--platform",
        "--prefix",
        "--python",
        "--python-version",
        "-r",
        "--requirement",
        "--root",
        "--src",
        "--target",
        "--trusted-host",
        "-t",
    }
)


@dataclass(frozen=True)
class DockerfileFinding:
    """One static-lint violation: the rule that fired, its 1-based line, and why.

    ``severity`` is ``"error"`` — the run refuses the source — or ``"warning"``, which
    the run prints and proceeds past.
    """

    rule: str
    line: int
    message: str
    severity: str = "error"


@dataclass(frozen=True)
class _Instruction:
    """One Dockerfile instruction: its word, its arguments joined across continuations,
    and the line each argument piece was written on.

    The pieces are joined with newlines and their starting lines kept beside them, so a
    match found anywhere inside the arguments maps back to the physical line that wrote
    it (:meth:`line_at`).
    """

    word: str
    args: str
    first_line: int
    piece_lines: tuple[int, ...]

    def line_at(self, offset: int) -> int:
        """The 1-based line ``offset`` within ``args`` was written on."""
        consumed = 0
        for piece_line, piece in zip(self.piece_lines, self.args.split("\n"), strict=False):
            if offset <= consumed + len(piece):
                return piece_line
            consumed += len(piece) + 1  # the newline the pieces were joined with
        return self.piece_lines[-1]


@dataclass(frozen=True)
class Recipe:
    """A source's Dockerfile: the path the build runs against, and the ``sha256:``
    digest of its text — the ``dockerfile_ref`` a record built from it carries.

    ``text`` is the bytes the lint read; ``build_recipe`` stages those bytes into the
    context copy, so the lint and the build see the same recipe with no re-read.
    ``warnings`` holds the advisory findings: they matter exactly when a build is about
    to happen, so they travel with the recipe for the run to print.
    """

    path: Path
    content_ref: str
    text: str = ""
    warnings: tuple[DockerfileFinding, ...] = ()


def _instructions(text: str) -> list[_Instruction]:
    """The instructions of ``text``, in order.

    A blank line and a comment line (leading ``#`` — parser directives included) are
    skipped; a line whose last non-blank character is a lone backslash continues onto
    the next line. A trailing ``\\r\\n`` ending reads the same as ``\\n``: the recipe is
    text, whatever wrote it.
    """
    instructions: list[_Instruction] = []
    lines = iter(enumerate(text.split("\n"), start=1))
    for number, line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _WORD.match(stripped)
        assert match is not None  # ``stripped`` is not empty
        word = match.group(1)
        pieces: list[str] = []
        piece_lines: list[int] = []
        segment = match.group(2)
        while True:
            body = segment  # both of segment's sources are already stripped
            if body.endswith("\\") and not body.endswith("\\\\"):
                pieces.append(body[:-1])
                piece_lines.append(number)
                following = next(lines, None)
                if following is None:
                    break
                number, segment_line = following
                segment = segment_line.strip()
                continue
            pieces.append(segment)
            piece_lines.append(number)
            break
        instructions.append(
            _Instruction(
                word=word.lower(),
                args="\n".join(pieces),
                first_line=piece_lines[0],
                piece_lines=tuple(piece_lines),
            )
        )
    return instructions


def lint_dockerfile(text: str) -> tuple[DockerfileFinding, ...]:
    """Every violation in the Dockerfile ``text``, in line order; an empty tuple for a
    clean recipe. Refusals (``severity="error"``) and advisories (``"warning"``) come
    back together; the caller sorts them.

    Instruction words are matched case-insensitively (Docker accepts ``copy tests``);
    paths and requirement spellings are matched as written, case-sensitively. An
    ``ONBUILD`` instruction is linted as the instruction it carries. A ``FROM`` may
    name an earlier stage instead of an image; any other reference must be pinned by
    digest. A UTF-8 BOM is stripped first: it is not part of the first instruction, and
    left in place it would turn ``FROM`` into a word the base rule never sees.
    """
    text = text.removeprefix("\ufeff")
    findings: list[DockerfileFinding] = []
    stages: set[str] = set()
    for instruction in _instructions(text):
        if instruction.word == "from":
            findings.extend(_from_findings(instruction, stages))
            stages.update(_stage_names(instruction.args))
        else:
            findings.extend(_instruction_findings(instruction))
    return tuple(sorted((*findings, *pin_findings(text)), key=lambda f: f.line))


def _instruction_findings(instruction: _Instruction) -> list[DockerfileFinding]:
    """The findings one instruction earns; an ``ONBUILD`` earns its inner one's, with
    the line put back onto the ``ONBUILD`` line the inner instruction sits under."""
    word = instruction.word
    if word == "onbuild" and instruction.args.strip():
        base = instruction.line_at(0) - 1
        return [
            replace(finding, line=finding.line + base)
            for sub in _instructions(instruction.args)
            for finding in _instruction_findings(sub)
        ]
    if word in ("copy", "add"):
        return _add_url_findings(instruction)
    if word == "run":
        exec_form = _exec_form(instruction)
        scanned = instruction if exec_form is None else exec_form
        return [*_pip_findings(scanned), *_fetch_findings(scanned)]
    return []


def _exec_form(instruction: _Instruction) -> _Instruction | None:
    """A ``RUN`` exec form as the shell-form instruction it runs.

    ``RUN ["pip","install","requests"]`` carries a JSON array, not a command line: the
    scanners read prose, so the array is rewritten to the arguments docker hands the
    executable — the elements joined with newlines, each kept on the line it was written
    on, so a finding still names its line. ``None`` when the arguments are not a JSON
    array of strings.
    """
    args = instruction.args
    if not args.startswith("["):
        return None
    try:
        elements, _end = json.JSONDecoder().raw_decode(args)
    except ValueError:
        return None
    if not isinstance(elements, list) or not all(isinstance(item, str) for item in elements):
        return None
    cursor = 0
    lines: list[int] = []
    for item in elements:
        offset = args.find(item, cursor)
        if offset >= 0:
            cursor = offset + len(item)
            lines.append(instruction.line_at(offset))
        else:  # an escaped spelling: the element is judged on the line before it
            lines.append(lines[-1] if lines else instruction.first_line)
    return replace(instruction, args="\n".join(elements), piece_lines=tuple(lines))


def _pip_findings(instruction: _Instruction) -> list[DockerfileFinding]:
    """The pip rule over one ``RUN``: every install command in it is read on its own —
    flags are not packages, a value flag consumes its value, and what remains must be
    pinned exactly. A requirements file is only read with ``--require-hashes``; an
    editable install pins nothing and is refused however it is spelled."""
    findings: list[DockerfileFinding] = []
    for match in _PIP_INSTALL.finditer(instruction.args):
        findings.extend(_install_findings(instruction, match.end()))
    return findings


def _install_findings(instruction: _Instruction, start: int) -> list[DockerfileFinding]:
    """The findings one install command earns, over the tokens between its ``install``
    and the next command boundary."""
    args = instruction.args
    boundary = _COMMAND_BOUNDARY.search(args, start)
    segment = args[start:] if boundary is None else args[start : boundary.start()]
    tokens = [(match.start() + start, match.group()) for match in re.finditer(r"\S+", segment)]
    require_hashes = "--require-hashes" in segment
    findings: list[DockerfileFinding] = []
    editable_at: int | None = None
    requirement_files: list[tuple[int, str]] = []
    index = 0
    while index < len(tokens):
        offset, token = tokens[index]
        bare = token.strip("'\"")  # shell quotes do not change the requirement
        lowered = bare.lower()
        index += 1
        if lowered.startswith("-"):
            if lowered in ("-e", "--editable"):
                editable_at = offset
            if lowered in ("-r", "--requirement") and "=" not in bare and index < len(tokens):
                file_offset, file_token = tokens[index]
                index += 1
                requirement_files.append((file_offset, file_token))
            elif lowered in _VALUE_FLAGS and "=" not in bare and index < len(tokens):
                index += 1
            continue
        if _PINNED_REQUIREMENT.fullmatch(bare):
            continue
        findings.append(
            DockerfileFinding(
                UNPINNED_PIP,
                instruction.line_at(offset),
                f"'{token}' is not pinned exactly (name==version)",
            )
        )
    if editable_at is not None:
        findings.append(
            DockerfileFinding(
                UNPINNED_PIP,
                instruction.line_at(editable_at),
                "editable installs ('-e') pin nothing and are refused",
            )
        )
    if not require_hashes:
        for file_offset, file_token in requirement_files:
            findings.append(
                DockerfileFinding(
                    UNPINNED_PIP,
                    instruction.line_at(file_offset),
                    f"'{file_token}' is a requirements file; it is only read with --require-hashes",
                )
            )
    return findings


def _stage_names(args: str) -> list[str]:
    """The stage names a ``FROM`` declares: the token after ``AS`` (either case)."""
    tokens = [token for token in args.split() if not token.startswith("--")]
    names = []
    for index, token in enumerate(tokens):
        if token.lower() == "as" and index + 1 < len(tokens):
            names.append(tokens[index + 1])
    return names


def _from_findings(instruction: _Instruction, stages: set[str]) -> list[DockerfileFinding]:
    """The base rule over one ``FROM``: its image reference — the first non-flag token
    that is not an ``AS`` name — must be ``scratch``, an already-declared stage name, or
    pinned by digest. Anything else (a bare name, a tag, a short or uppercase digest, an
    ARG-substituted reference) cannot be reproduced, so it is refused."""
    tokens = [token for token in instruction.args.split() if not token.startswith("--")]
    image = tokens[0] if tokens else None
    if image is None or image == "scratch" or image in stages or _PINNED.fullmatch(image):
        return []
    return [
        DockerfileFinding(
            UNPINNED_BASE,
            instruction.line_at(_args_offset(instruction.args, image)),
            f"base image '{image}' is not pinned by digest (name@sha256:<64 hex digits>)",
        )
    ]


def _args_offset(args: str, token: str) -> int:
    """Where ``token`` sits inside ``args``, for the line a finding names."""
    offset = args.find(token)
    return offset if offset >= 0 else 0


def _add_url_findings(instruction: _Instruction) -> list[DockerfileFinding]:
    """The network advisory over one ``ADD`` (a ``COPY`` fetches nothing): every source
    that is a URL is a warning — the build would download whatever it names."""
    return [
        DockerfileFinding(
            NETWORK_FETCH,
            instruction.line_at(offset),
            f"'{source}' is fetched from the network at build time",
            severity=WARNING,
        )
        for offset, source in _copy_sources(instruction.args)
        if _URL.match(source) is not None
    ]


def _fetch_findings(instruction: _Instruction) -> list[DockerfileFinding]:
    """The network advisory over one ``RUN``: every fetch tool invoked at a command
    position warns once — the build would run it, and the network would answer it."""
    found: list[tuple[int, str]] = []
    for match in _FETCH.finditer(instruction.args):
        tool = " ".join(match.group(1).split())
        if all(tool != seen for _offset, seen in found):
            found.append((match.start(1), tool))
    return [
        DockerfileFinding(
            NETWORK_FETCH,
            instruction.line_at(offset),
            f"'{tool}' fetches from the network at build time",
            severity=WARNING,
        )
        for offset, tool in found
    ]


def _copy_sources(args: str) -> list[tuple[int, str]]:
    """The source paths of one ``COPY``/``ADD`` argument list, with the offset of each
    inside ``args``.

    ``--``-flags (``--chown=``, ``--from=``, ``--link``) name no path and are dropped.
    A JSON array is its own argument list — its last element is the destination; in
    shell form every token but the last is a source, and a lone token is judged as a
    source too, since docker refuses a ``COPY`` without a destination anyway.
    """
    tokens = [(match.start(), match.group()) for match in re.finditer(r"\S+", args)]
    head = 0
    while head < len(tokens) and tokens[head][1].startswith("--"):
        head += 1
    rest = tokens[head:]
    if rest and rest[0][1].startswith("["):
        try:
            elements, _end = json.JSONDecoder().raw_decode(args, rest[0][0])
        except ValueError:
            elements = None
        if isinstance(elements, list):
            chosen = elements if len(elements) == 1 else elements[:-1]
            return [
                (args.index(str(item), rest[0][0]), str(item))
                for item in chosen
                if isinstance(item, str) and item
            ]
    if len(rest) >= 2:
        return rest[:-1]
    return rest


def linted_dockerfile(source: SourceConfig, *, config_dir: Path | None = None) -> Recipe:
    """Resolve, read and lint the source's Dockerfile; ConfigError names every refusal.

    A relative ``environment.dockerfile`` resolves against ``config_dir`` — the config
    file's directory — and the recipe is read as text there, a UTF-8 BOM stripped (it is
    not part of the recipe any more than of its first instruction). Every error-severity
    finding is reported, one problem line per finding, in line order — the build never
    starts while one stands; the warnings come back on the ``Recipe`` for the run to
    print. The ``Recipe`` carries the text it read, so the build stages the linted bytes
    rather than re-reading a file that may have changed.
    """
    value = source.environment.dockerfile
    assert value is not None  # the loader admits exactly one of dockerfile, image
    path = Path(value)
    if not path.is_absolute():
        path = (config_dir if config_dir is not None else Path.cwd()) / path
    where = f"sources.{source.id}.environment.dockerfile"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError([f"{where}: file not found"]) from None
    except UnicodeDecodeError:
        raise ConfigError([f"{where}: cannot be read (not UTF-8 text)"]) from None
    except OSError as error:
        raise ConfigError([f"{where}: cannot be read ({error.strerror})"]) from None
    findings = lint_dockerfile(text)
    refusals = [finding for finding in findings if finding.severity != WARNING]
    if refusals:
        raise ConfigError(
            [f"{where}:{finding.line}: {finding.rule}: {finding.message}" for finding in refusals]
        )
    return Recipe(
        path=path,
        content_ref="sha256:" + hashlib.sha256(text.encode()).hexdigest(),
        text=text,
        warnings=tuple(finding for finding in findings if finding.severity == WARNING),
    )


@contextlib.contextmanager
def staged_context(
    source: Path, *, exclude: Sequence[str] = (), test_paths: Sequence[str] = ()
) -> Iterator[Path]:
    """A copy of ``source`` in a fresh temporary directory, minus every test path.

    Removed: a test-named directory at any depth (``test``, ``tests``, ``testing``,
    ``e2e`` — the names :func:`assay.collect.paths.is_test_path` keys on, under which
    every file is a test path), every file ``is_test_path`` calls a test path — the
    default matcher and, beside it, the ``test_paths`` globs a caller passes (a
    configured list adds to the default, it never replaces it) — and every ``exclude``
    entry — a context-relative path, or a directory with everything under it.
    Everything else is copied, contents included; directories that lose all their
    files still exist in the copy. A symlink is never copied and never followed: the
    copy holds no link out of the context, and nothing outside the context is ever read.

    The directory exists only inside the ``with`` block; it is deleted on every exit, a
    raise inside the block included.
    """
    temporary = tempfile.TemporaryDirectory(prefix="assay-context-")
    try:
        staged = Path(temporary.name)
        _stage_tree(
            source,
            staged,
            frozenset(posixpath.normpath(name) for name in exclude),
            tuple(test_paths),
        )
        yield staged
    finally:
        with contextlib.suppress(OSError):  # best effort: the body's error is the one that surfaces
            temporary.cleanup()


def _stage_tree(
    source: Path, staged: Path, exclude: frozenset[str], test_paths: tuple[str, ...]
) -> None:
    """Copy ``source`` into ``staged`` without its test paths, ``exclude`` entries and
    symlinks. Directory symlinks are not descended; a surviving directory is created
    even when nothing in it survives."""
    for root, directories, files in os.walk(source, followlinks=False):
        here = Path(root)
        relative = here.relative_to(source)
        directories[:] = sorted(
            name
            for name in directories
            if name not in _TEST_DIR_NAMES and not (here / name).is_symlink()
        )
        for name in directories:
            (staged / relative / name).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            path = here / name
            key = (relative / name).as_posix()
            if (
                path.is_symlink()
                or key in exclude
                or any(key.startswith(entry + "/") for entry in exclude)
                or is_test_path(key)
                or is_test_path(key, test_paths)
            ):
                continue
            destination = staged / relative / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, destination)


def build_recipe(
    recipe: Recipe,
    tag: str,
    *,
    exclude: Sequence[str] = (),
    test_paths: Sequence[str] = (),
    process: ProcessRunner = subprocess_runner,
    secrets: Sequence[str] = (),
    mirror: str = "",
) -> str:
    """Build ``tag`` from ``recipe`` and pin the result by digest — from a staged copy
    of the context, never the recipe's own directory, never the working directory.

    The context (:func:`staged_context`) is the recipe's directory with every test path
    removed; the Dockerfile handed to ``docker build --file`` is the staged copy written
    from ``recipe.text`` — the bytes the lint read — so the lint and the build see the
    same recipe with no re-read. The staging is deleted when the build ends, a build
    failure included; :func:`assay.docker.build_image` pins what was built by digest.

    ``test_paths`` is the source's own definition of its tests — the same globs that
    split the diff — and the staging removes whatever they match beside the default
    matcher. ``exclude`` removes further context-relative paths: a caller that already
    knows test files by name — a task's F2P/P2P files, gold-only files — can name them
    here. The run wires ``test_paths`` and none of ``exclude`` today, because the build
    happens once per source, before any candidate exists whose per-candidate test files
    could be known: the any-depth test-directory and test-file-pattern removal is what
    carries the isolation, and per-candidate excludes remain an open call.
    """
    with staged_recipe(recipe, exclude=exclude, test_paths=test_paths) as (staged, _digest):
        return build_image(
            staged / recipe.path.name, staged, tag, mirror=mirror, process=process, secrets=secrets
        )


# --- the context digest, the overlay and the reuse (COLLECTOR 5.4, reuse before rebuild)


class OverlayRejected(Exception):
    """The install overlay failed for good (``environment.setup``): the cheap path and
    the rebuild after it, or the one overlay a prebuilt image gets. ``detail`` is the
    scrubbed tail of what the install printed, for the decision's detail."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def context_digest(tree: Path) -> str:
    """The ``sha256:`` of a build context at ``tree``: every file, sorted by path, each
    with its mode and its content digest, each field length-prefixed. A symlink is never
    read: the staging copies none."""
    files: list[tuple[str, str, str]] = []
    for root, directories, names in os.walk(tree):
        here = Path(root)
        directories[:] = sorted(name for name in directories if not (here / name).is_symlink())
        for name in sorted(names):
            path = here / name
            if path.is_symlink():
                continue
            relative = path.relative_to(tree).as_posix()
            mode = stat.S_IMODE(path.stat().st_mode)
            files.append((relative, f"{mode:o}", _content_ref(path)))
    digest = hashlib.sha256()
    for where, spelling, ref in sorted(files):
        for piece in (where, spelling, ref):
            data = piece.encode()
            digest.update(len(data).to_bytes(8) + data)
    return "sha256:" + digest.hexdigest()


def _content_ref(path: Path) -> str:
    """The ``sha256:`` of the file's bytes, read in bounded memory."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_READ_BYTES):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


# How much of one file the digests hold at once: a context file can be any size, and
# nothing here reads it whole.
_READ_BYTES = 1024 * 1024


# The most a freeze may print (COLLECTOR 5.4): a frozen lockfile is a few kilobytes of
# pins; five mebibytes is a log, not a lock, and is refused as a gold blob is capped.
FREEZE_MAX_BYTES = 5 * 1024 * 1024


@contextlib.contextmanager
def staged_recipe(
    recipe: Recipe, *, exclude: Sequence[str] = (), test_paths: Sequence[str] = ()
) -> Iterator[tuple[Path, str]]:
    """The staged context with the recipe written in, and its digest.

    Yields ``(staged directory, digest)`` — the digest covers the recipe's text as the
    lint read it, so whatever a ``COPY`` can name and the recipe itself are one key.
    ``exclude`` removes further context-relative paths, as :func:`staged_context` does
    (the run's own builds wire none; a caller that knows test files by name still can).
    The staging is deleted on every exit, a raise included."""
    with staged_context(recipe.path.parent, exclude=exclude, test_paths=test_paths) as staged:
        staged_recipe_path = staged / recipe.path.name
        staged_recipe_path.write_text(recipe.text, encoding="utf-8")
        yield staged, context_digest(staged)


def install_overlay(
    source: SourceConfig,
    *,
    image_digest: str,
    dockerfile_ref: str,
    tree: Path,
    cache: ImageCache,
    process: ProcessRunner,
    secrets: Sequence[str] = (),
    recipe: Recipe | None,
    journal: RunJournal | None,
    put_blob: Callable[[bytes], str],
) -> tuple[str, str, str | None]:
    """The image digest one candidate's validation runs in, the lock digest that image
    was made for, and the frozen lockfile's blob reference (``environment.setup`` and
    ``environment.freeze``, COLLECTOR 5.4).

    ``tree`` is the tree at the candidate's own commit, whose dependency set the
    install is for — and the install writes into it, so a caller hands a copy it can
    spare. The tree's lock digest keys the cache, beside the image the overlay is
    installed over (the same lock over a rebuilt recipe image is another overlay), and a
    hit counts only while the stored command is the command as configured (an entry
    installed by another command is not what this one is good for): a hit whose image
    the daemon still holds is the candidate's digest, and nothing runs. A tree that
    names no lock file says nothing another commit could share: nothing is looked up
    for it and nothing stored. A miss installs the source's setup in a container of
    ``image_digest`` over ``tree``, commits it, and stores it under the image it was
    installed over. A failure is the cheap path failing: a Dockerfile source's recipe
    image is rebuilt (cache bypassed, the new digest stored) and the overlay is tried
    once more over that image; a second failure — or a first one on a source whose
    image is prebuilt, which has no recipe — raises :class:`OverlayRejected`, the
    candidate's rejection.

    A source that names ``environment.freeze`` has it run once per dependency set, in a
    container of the image the dependencies live in — the committed one after an
    install, the cached one on a hit — and whatever it prints, read as UTF-8 and neither
    empty nor over :data:`FREEZE_MAX_BYTES`, is stored once through ``put_blob``; the
    reference lands in the cache entry, where one is stored, and in every record
    admitted under that image. A freeze that fails, prints nothing or prints too much is
    said on stderr and the environment is recorded without a frozen lock: the freeze is a
    record of what was installed, not a gate."""
    mirror = source.environment.mirror_prefix or ""
    setup = _with_mirror(source.environment.setup, mirror)
    freeze = _with_mirror(source.environment.freeze, mirror)
    lock = lock_digest(tree, extra=source.environment.lockfiles)
    key = image_key(source.id, dockerfile_ref, lock, base=image_digest, mirror=mirror)
    cached = cache.get(key) if lock else None
    if (
        cached is not None
        and image_present(cached.image, process=process)
        and cached.command == tuple(setup)
    ):
        frozen = cached.frozen_lock_ref
        if freeze and frozen is None:
            frozen = _freeze_said(source, cached.image, tree, freeze, process, put_blob)
            cache.put(
                key,
                image=cached.image,
                how=cached.how,
                command=cached.command,
                lock_digest=cached.lock_digest,
                frozen_lock_ref=frozen,
            )
        if journal is not None:
            journal.image_reused(source.id, cached.image)
        return cached.image, lock, frozen
    base = image_digest
    try:
        overlaid = overlay_install(
            image_digest,
            tree,
            setup,
            timeout=source.environment.setup_timeout,
            process=process,
            secrets=secrets,
        )
    except RunnerInstallError as first:
        if recipe is None:  # a prebuilt image has no recipe to rebuild: rejected at once
            raise OverlayRejected(str(first)) from None
        try:
            rebuilt, rebuilt_key = _rebuilt_recipe_image(
                source, recipe, process=process, secrets=secrets, mirror=mirror
            )
        except RunnerInstallError as second:
            raise OverlayRejected(str(second)) from None
        if journal is not None:
            journal.image_rebuilt(source.id, rebuilt)
        cache.put(rebuilt_key, image=rebuilt, how="built")
        base = rebuilt
        try:
            overlaid = overlay_install(
                rebuilt,
                tree,
                setup,
                timeout=source.environment.setup_timeout,
                process=process,
                secrets=secrets,
            )
        except RunnerInstallError as second:
            raise OverlayRejected(str(second)) from None
    frozen = None
    if freeze:
        frozen = _freeze_said(source, overlaid, tree, freeze, process, put_blob)
    if lock:
        cache.put(
            image_key(source.id, dockerfile_ref, lock, base=base, mirror=mirror),
            image=overlaid,
            how="overlaid",
            command=tuple(setup),
            lock_digest=lock,
            frozen_lock_ref=frozen,
        )
    if journal is not None:
        journal.image_overlaid(source.id, overlaid, lock)
    return overlaid, lock, frozen


def _with_mirror(words: Sequence[str], mirror: str) -> tuple[str, ...]:
    """The command's words with ``{mirror}`` filled where a mirror is named; a
    ``{mirror}`` under no mirror is refused when the config loads, so none reaches
    here."""
    if not mirror:
        return tuple(words)
    return tuple(word.replace("{mirror}", mirror) for word in words)


def _freeze_said(
    source: SourceConfig,
    image: str,
    tree: Path,
    freeze: Sequence[str],
    process: ProcessRunner,
    put_blob: Callable[[bytes], str],
) -> str | None:
    """Run the freeze in a container of ``image`` over ``tree`` and answer the blob
    reference of what it printed, or ``None`` — with the reason on stderr — where the
    freeze fails, prints nothing, or prints more than :data:`FREEZE_MAX_BYTES`."""
    code, printed = freeze_output(
        image,
        tree,
        freeze,
        timeout=source.environment.setup_timeout,
        process=process,
    )
    if code != 0:
        print(
            f"assay: source {source.id}: the freeze ended with exit {code};"
            " the environment is recorded without a frozen lock",
            file=sys.stderr,
        )
        return None
    if not printed.strip():
        print(
            f"assay: source {source.id}: the freeze printed nothing usable;"
            " the environment is recorded without a frozen lock",
            file=sys.stderr,
        )
        return None
    if len(printed.encode("utf-8")) > FREEZE_MAX_BYTES:
        print(
            f"assay: source {source.id}: the freeze printed more than"
            f" {FREEZE_MAX_BYTES} bytes; the environment is recorded without a frozen lock",
            file=sys.stderr,
        )
        return None
    return put_blob(printed.encode("utf-8"))


def _rebuilt_recipe_image(
    source: SourceConfig,
    recipe: Recipe,
    *,
    process: ProcessRunner,
    secrets: Sequence[str] = (),
    mirror: str,
) -> tuple[str, str]:
    """The recipe's image built again — the cache bypassed for the build, the new digest
    stored under the recipe's key — as ``(digest, key)``. The staging is the recipe's
    own directory minus every test path, exactly as the first build staged it. The build
    runs under a tag of this call's own, so two candidates rebuilding beside each other
    cannot hand one the other's read-back; the tag stays, naming the digest the cache
    stores, and the mirror stands over the rebuild as it stood over the first build."""
    tag = f"assay-rebuild-{uuid.uuid4().hex[:12]}"
    with staged_recipe(recipe, test_paths=source.test_paths) as (staged, context):
        digest = build_image(
            staged / recipe.path.name,
            staged,
            tag,
            mirror=mirror,
            process=process,
            secrets=secrets,
        )
    return digest, image_key(source.id, recipe.content_ref, context, mirror=mirror)
