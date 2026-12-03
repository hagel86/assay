"""The Dockerfile environment (E2, COLLECTOR 5.4): the static lint over the recipe.

A source may name ``environment.dockerfile`` — a reviewed Dockerfile kept beside the
config — instead of a prebuilt ``environment.image``. Before anything is built, the
recipe is read and linted statically. The lint is a pure function over the Dockerfile
text; its rules refuse a recipe that would leak the tests into the agent image
(``COPY``/``ADD`` of ``tests``, or of the whole context when the context holds tests),
leave the base image unpinned, or install an unpinned Python requirement. Every
violation is a :class:`DockerfileFinding` and all of them are reported together, in
line order: the build never starts while one stands.

The build context is the Dockerfile's own directory, so ``COPY`` of a path under it
reaches only what sits beside the recipe; :func:`linted_dockerfile` checks whether a
``tests`` entry exists there and lets the whole-context rule refuse the copy when it
does. The resolved recipe is returned with the ``sha256:`` digest of its text — the
content reference a task record carries as ``dockerfile_ref``, so the recipe a record
was built from is pinned as immutably as the image built from it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import posixpath
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from assay.config.errors import ConfigError
from assay.config.schema import SourceConfig
from assay.docker import build_image, subprocess_runner

__all__ = [
    "DockerfileFinding",
    "Recipe",
    "build_recipe",
    "lint_dockerfile",
    "linted_dockerfile",
    "staged_context",
]

# Rules as the findings name them: the tests rule, the whole-context variant of it, the
# base-image rule and the pip rule.
COPY_TESTS = "copy_tests"
COPY_CONTEXT = "copy_context"
UNPINNED_BASE = "unpinned_base"
UNPINNED_PIP = "unpinned_pip"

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
    the run prints and proceeds past. (The field is added in the red commit so the new
    tests type-check against the findings they will assert on; the warning rules that
    produce it land in green.)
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
    """

    path: Path
    content_ref: str
    text: str = ""


def _instructions(text: str) -> list[_Instruction]:
    """The instructions of ``text``, in order.

    A blank line and a comment line (leading ``#`` — parser directives included) are
    skipped; a line whose last non-blank character is a lone backslash continues onto
    the next line. A trailing ``\\r\\n`` ending reads the same as ``\\n``: the recipe is
    text, whatever wrote it.
    """
    instructions: list[_Instruction] = []
    raw = text.split("\n")
    index = 0
    while index < len(raw):
        stripped = raw[index].strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        match = _WORD.match(stripped)
        assert match is not None  # ``stripped`` is not empty
        word = match.group(1)
        pieces: list[str] = []
        piece_lines: list[int] = []
        segment = match.group(2)
        while True:
            body = segment.rstrip()
            if body.endswith("\\") and not body.endswith("\\\\"):
                pieces.append(body[:-1])
                piece_lines.append(index + 1)
                index += 1
                if index >= len(raw):
                    break
                segment = raw[index].strip()
                continue
            pieces.append(segment)
            piece_lines.append(index + 1)
            index += 1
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


def lint_dockerfile(text: str, *, context_has_tests: bool = False) -> tuple[DockerfileFinding, ...]:
    """Every violation in the Dockerfile ``text``, in line order; an empty tuple for a
    clean recipe. ``context_has_tests`` says whether the build context holds a ``tests``
    entry, which turns ``COPY .``/``ADD .`` of the whole context into a leak.

    Instruction words are matched case-insensitively (Docker accepts ``copy tests``);
    paths and requirement spellings are matched as written, case-sensitively. An
    ``ONBUILD`` instruction is linted as the instruction it carries. A ``FROM`` may
    name an earlier stage instead of an image; any other reference must be pinned by
    digest.
    """
    findings: list[DockerfileFinding] = []
    stages: set[str] = set()
    for instruction in _instructions(text):
        if instruction.word == "from":
            findings.extend(_from_findings(instruction, stages))
            stages.update(_stage_names(instruction.args))
        else:
            findings.extend(_instruction_findings(instruction, context_has_tests))
    return tuple(findings)


def _instruction_findings(
    instruction: _Instruction, context_has_tests: bool
) -> list[DockerfileFinding]:
    """The findings one instruction earns; an ``ONBUILD`` earns its inner one's, with
    the line put back onto the ``ONBUILD`` line the inner instruction sits under."""
    word = instruction.word
    if word == "onbuild" and instruction.args.strip():
        base = instruction.line_at(0) - 1
        return [
            replace(finding, line=finding.line + base)
            for sub in _instructions(instruction.args)
            for finding in _instruction_findings(sub, context_has_tests)
        ]
    if word in ("copy", "add"):
        return _copy_findings(instruction, context_has_tests)
    if word == "run":
        return _pip_findings(instruction)
    return []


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


def _copy_findings(instruction: _Instruction, context_has_tests: bool) -> list[DockerfileFinding]:
    """The tests rule over one ``COPY``/``ADD``: every source path that is ``tests`` or
    under ``tests/`` — the paths the gold tests would ride into the agent image — is a
    finding, and so is copying the whole context when the context holds tests."""
    findings: list[DockerfileFinding] = []
    for offset, source in _copy_sources(instruction.args):
        normalized = posixpath.normpath(source)
        if normalized == "tests" or normalized.startswith("tests/"):
            findings.append(
                DockerfileFinding(
                    COPY_TESTS,
                    instruction.line_at(offset),
                    f"copying '{source}' puts the tests in the agent image",
                )
            )
        elif normalized in (".", "..", "./") and context_has_tests:
            findings.append(
                DockerfileFinding(
                    COPY_CONTEXT,
                    instruction.line_at(offset),
                    f"copying '{source}' copies the whole build context, and it holds tests",
                )
            )
    return findings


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
    """Resolve, read and lint the source's Dockerfile; ConfigError names every problem.

    A relative ``environment.dockerfile`` resolves against ``config_dir`` — the config
    file's directory — and the recipe is read as text there. The build context is the
    recipe's own directory, so the whole-context rule fires when a ``tests`` entry sits
    in it. Every finding is reported, one problem line per finding, in line order — the
    build never starts while one stands.
    """
    value = source.environment.dockerfile
    assert value is not None  # the loader admits exactly one of dockerfile, image
    path = Path(value)
    if not path.is_absolute():
        path = (config_dir if config_dir is not None else Path.cwd()) / path
    where = f"sources.{source.id}.environment.dockerfile"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError([f"{where}: file not found"]) from None
    except UnicodeDecodeError:
        raise ConfigError([f"{where}: cannot be read (not UTF-8 text)"]) from None
    except OSError as error:
        raise ConfigError([f"{where}: cannot be read ({error.strerror})"]) from None
    findings = lint_dockerfile(text, context_has_tests=path.parent.joinpath("tests").exists())
    if findings:
        raise ConfigError(
            [f"{where}:{finding.line}: {finding.rule}: {finding.message}" for finding in findings]
        )
    return Recipe(path=path, content_ref="sha256:" + hashlib.sha256(text.encode()).hexdigest())


class ProcessRunner(Protocol):
    """STUB (red commit): the docker process seam the new build entry takes.

    The real protocol is :class:`assay.docker.ProcessRunner`; this local stand-in
    keeps the new tests type-checking before the real import replaces it in green.
    """

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]: ...


@contextlib.contextmanager
def staged_context(source: Path, *, exclude: Sequence[str] = ()) -> Iterator[Path]:
    """STUB (red commit): the staged context is not built yet.

    Yields the source directory itself, so every new staging test fails on an
    assertion (the tree still holds the test paths it must have removed, and
    nothing is cleaned up). The real body copies ``source`` into a fresh
    temporary directory minus every test path and ``exclude`` entry.
    """
    yield source


def build_recipe(
    recipe: Recipe,
    tag: str,
    *,
    exclude: Sequence[str] = (),
    process: ProcessRunner = subprocess_runner,
    secrets: Sequence[str] = (),
) -> str:
    """STUB (red commit): builds from the recipe's own directory, as before staging.

    The real body stages :func:`staged_context` around :func:`assay.docker.build_image`,
    handing docker the staged copy of both the context and the Dockerfile.
    """
    return build_image(recipe.path, recipe.path.parent, tag, process=process, secrets=secrets)
