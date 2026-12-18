"""A trial's setup command: the command the eval config names for a task's source, run offline
in a fresh copy of the base tree before any sandbox of the agent's is made, so that the agent
can run the repository's own tests. ``execute_trial`` and ``record_trial`` are
``assay.eval.trial``'s with the setup command in them; where the task's source names none,
each is the other, call for call.
"""

from __future__ import annotations

from assay.eval.trial import TrialExecution, TrialOutcome, execute_trial, record_trial

__all__ = ["TrialExecution", "TrialOutcome", "execute_trial", "record_trial"]
