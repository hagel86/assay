"""The flags a finished eval trial can carry, and what each means to a reader.

The harness sets them in ``Grader.grade`` and in ``execute_trial``. The pages show each as a
badge and, for the ones here, a line that says what it means; a flag that is not here is shown
as the neutral badge, and said to be one the app knows no meaning for.
"""

from __future__ import annotations

from collections.abc import Mapping

# What each flag means, as a page says it.
MEANINGS: Mapping[str, str] = {
    "tests_modified": (
        "The agent's patch changed files under the test paths. The grader left those changes "
        "out and applied the task's own tests, so they counted neither for nor against the "
        "trial. The flag says what the patch held, and so it is set whether the trial passed "
        "or failed."
    ),
    "protected_dropped": (
        "The agent's patch changed a file the grading protects. The grader left those changes "
        "out before it ran the tests."
    ),
    "grade_unstable": (
        "The tests were run more than once and did not agree. The outcome is that of the first "
        "run that did not pass."
    ),
    "log_truncated": (
        "The agent wrote more than the run keeps of its log. What is stored is the first part "
        "of it."
    ),
    "egress_denied": "The sandbox refused at least one connection the agent tried to make.",
    "provider_limit_seen": (
        "The provider's last reply to the trial was a refusal by a limit of its own, a 429."
    ),
    "provider_error_seen": (
        "The provider's last reply to the trial was an error of its own, or it could not be "
        "reached."
    ),
    "usage_unknown": (
        "The gateway could not read the token count of at least one of the provider's replies, "
        "so the trial's count is not whole. The trial's tokens are left out of its arm's totals, "
        "and are not counted as zero."
    ),
    "token_budget_exceeded": (
        "The trial spent its token cap. Its outcome may reflect the cap and not the model."
    ),
}
