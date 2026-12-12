"""A test of a function planted for a measurement of the gate; nothing here is to be merged."""

from assay.review.queue import _planted_and_tested


def test_the_planted_function_adds_one() -> None:
    # Kills every mutant of the planted function, so that the entry each is given on the
    # allowlist is one the tests have made unneeded.
    assert _planted_and_tested(2) == 3
    assert _planted_and_tested(-1) == 0
