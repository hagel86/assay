"""The error type shared by parsing and secret resolution, and how a problem names its file."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePath


class ConfigError(Exception):
    """Every problem found in a config; ``problems`` holds one path-led message each.

    ``file`` names the config file the problems were found in, as it was given to
    ``load_config``. A rule checked after the loading leaves it ``None``, and the command
    that caught the error names its own config file instead.
    """

    file: str | None = None

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("invalid config:\n" + "\n".join(f"  - {p}" for p in self.problems))


def placed(file: str | None, problem: str) -> str:
    """``problem`` under the config file it was found in: ``<file>: <key path>: <message>``.

    A problem about the file itself leads with the file's name (``assay.yml: file not
    found``, ``assay.yml:3: invalid YAML``): it keeps its line and takes the file as the
    command was given it, in place of the name. With no file, the problem as it is.
    """
    if file is None:
        return problem
    name = PurePath(file).name
    if problem.startswith(f"{name}:") or problem.startswith(f"{name} "):
        return file + problem[len(name) :]
    return f"{file}: {problem}"
