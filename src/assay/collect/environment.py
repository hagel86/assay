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

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, replace
from pathlib import Path

from assay.config.schema import SourceConfig

__all__ = ["DockerfileFinding", "Recipe", "lint_dockerfile", "linted_dockerfile"]

# Rules as the findings name them: the tests rule, the whole-context variant of it, the
# base-image rule, and (from a later green) the pip rule.
COPY_TESTS = "copy_tests"
COPY_CONTEXT = "copy_context"
UNPINNED_BASE = "unpinned_base"

# A digest-pinned image reference: ``name@sha256:<64 hex digits>`` or the bare digest —
# the same shape ``assay.docker`` pins ``environment.image`` by.
_PINNED = re.compile(r"(?:.+@)?(sha256:[0-9a-f]{64})")
_WORD = re.compile(r"(\S+)\s*(.*)$")


@dataclass(frozen=True)
class DockerfileFinding:
    """One static-lint violation: the rule that fired, its 1-based line, and why."""

    rule: str
    line: int
    message: str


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
    digest of its text — the ``dockerfile_ref`` a record built from it carries."""

    path: Path
    content_ref: str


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
    return []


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
    file's directory — and the recipe is read as text there.
    """
    value = source.environment.dockerfile
    assert value is not None  # the loader admits exactly one of dockerfile, image
    path = Path(value)
    if not path.is_absolute():
        path = (config_dir if config_dir is not None else Path.cwd()) / path
    text = path.read_text(encoding="utf-8")
    return Recipe(path=path, content_ref="sha256:" + hashlib.sha256(text.encode()).hexdigest())
