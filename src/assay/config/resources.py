"""``environment.resources`` as a collector config writes it: the processors and the memory a
source's test containers are limited to, each a text the loader checks and keeps as written."""

from __future__ import annotations

import re
from typing import Any, Protocol

# Six digits of processors, and of their fraction; twelve of a memory in MiB, a zettabyte and
# more. No machine names more, and read as more they are no number: a float of a longer text is
# an infinity, and a whole number of more digits than Python reads is its error, not a refusal.
_CPU = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?")
_MEMORY = re.compile(r"([0-9]{1,12})(Mi|Gi|Ti)")
# How many MiB one of each unit of memory names.
_MIB_OF = {"Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
_CPU_MESSAGE = 'expected a positive number, written as "4" or "0.5"'
_MEMORY_MESSAGE = 'expected a size, written as "512Mi", "16Gi" or "2Ti"'


class Problems(Protocol):
    """Where a loader's refusals go, one line by path and message."""

    def add(self, path: str, message: str) -> None: ...


def cpus_of(text: str) -> float | None:
    """The processors ``text`` names; None where it names none, being no positive number."""
    if _CPU.fullmatch(text) is None:
        return None
    number = float(text)
    return number if number > 0 else None


def mib_of(text: str) -> int | None:
    """The memory ``text`` names, in MiB; None where it names none, being no whole number of
    Mi, Gi or Ti over nothing."""
    found = _MEMORY.fullmatch(text)
    if found is None:
        return None
    mib = int(found[1]) * _MIB_OF[found[2]]
    return mib if mib > 0 else None


def cpu(value: Any, path: str, problems: Problems) -> str | None:
    """``environment.resources.cpu``, as written where it is a positive number. The refusal is
    one fixed line: it quotes nothing of the value."""
    if not isinstance(value, str):
        problems.add(path, "expected a string")
        return None
    if cpus_of(value) is None:
        problems.add(path, _CPU_MESSAGE)
        return None
    return value


def memory(value: Any, path: str, problems: Problems) -> str | None:
    """``environment.resources.memory``, as written where it is a size over nothing. The
    refusal is one fixed line: it quotes nothing of the value."""
    if not isinstance(value, str):
        problems.add(path, "expected a string")
        return None
    if mib_of(value) is None:
        problems.add(path, _MEMORY_MESSAGE)
        return None
    return value
