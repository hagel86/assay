"""A run's budget of test containers: how many may be going at once, whatever asks."""

from __future__ import annotations

import os
import threading


class ContainerBudget:
    """``permits`` containers at once, whatever asks for one.

    A validation holds a container for as long as it goes (:meth:`take`) and one more for
    each run it sets beside another, when one is to spare (:meth:`try_take`). With one
    container nothing can go beside anything.
    """

    def __init__(self, permits: int) -> None:
        if permits < 1:
            raise ValueError(f"a run's budget of containers is at least 1, not {permits}")
        self.permits = permits
        self._free = permits
        self._condition = threading.Condition()

    @classmethod
    def for_the_run(cls, asked: int | None) -> ContainerBudget:
        """The budget of a run asked for ``asked`` containers; with ``None`` — a config that
        says nothing — one container for every two of the machine's processors, and one at
        least: a machine that does not tell of its processors counts one."""
        if asked is None:
            processors = os.cpu_count()
            asked = 1 if processors is None else max(1, divmod(processors, 2)[0])
        return cls(asked)

    @property
    def free(self) -> int:
        """How many containers nothing holds."""
        with self._condition:
            return self._free

    def take(self) -> None:
        """Hold a container, waiting for one to be free."""
        with self._condition:
            self._condition.wait_for(lambda: self._free > 0)
            self._free -= 1

    def try_take(self) -> bool:
        """Hold a container if one is free; False when none is, and nothing held."""
        with self._condition:
            if self._free == 0:
                return False
            self._free -= 1
            return True

    def give_back(self) -> None:
        """Let go of a container held."""
        with self._condition:
            self._free += 1
            self._condition.notify()
