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
from dataclasses import dataclass
from pathlib import Path

from assay.config.schema import SourceConfig

__all__ = ["DockerfileFinding", "Recipe", "lint_dockerfile", "linted_dockerfile"]


@dataclass(frozen=True)
class DockerfileFinding:
    """One static-lint violation: the rule that fired, its 1-based line, and why."""

    rule: str
    line: int
    message: str


@dataclass(frozen=True)
class Recipe:
    """A source's Dockerfile: the path the build runs against, and the ``sha256:``
    digest of its text — the ``dockerfile_ref`` a record built from it carries."""

    path: Path
    content_ref: str


def lint_dockerfile(text: str, *, context_has_tests: bool = False) -> tuple[DockerfileFinding, ...]:
    """Every violation in the Dockerfile ``text``, in line order; an empty tuple for a
    clean recipe. ``context_has_tests`` says whether the build context holds a ``tests``
    entry, which turns ``COPY .``/``ADD .`` of the whole context into a leak.
    """
    _ = text, context_has_tests
    return ()


def linted_dockerfile(source: SourceConfig, *, config_dir: Path | None = None) -> Recipe:
    """Resolve, read and lint the source's Dockerfile; ConfigError names every problem.

    A relative ``environment.dockerfile`` resolves against ``config_dir`` — the config
    file's directory — and the recipe is read as text there. The stub refuses nothing.
    """
    value = source.environment.dockerfile
    assert value is not None  # the loader admits exactly one of dockerfile, image
    path = Path(value)
    if not path.is_absolute():
        path = (config_dir if config_dir is not None else Path.cwd()) / path
    text = path.read_text(encoding="utf-8")
    return Recipe(path=path, content_ref="sha256:" + hashlib.sha256(text.encode()).hexdigest())
