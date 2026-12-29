"""Tests for the reservoir that bounds CPU and memory footprint samples."""

import random

import pytest

from scalene.sorted_reservoir import sorted_reservoir


@pytest.mark.parametrize("n", [12, 20, 50])
def test_every_item_is_equally_likely_to_be_kept(n: int) -> None:
    random.seed(0)
    k = 10
    trials = 5000
    kept = [0] * n
    for _ in range(trials):
        reservoir = sorted_reservoir(k)
        for i in range(n):
            reservoir.append(i)
        assert len(reservoir) == k
        for i in reservoir.reservoir:
            kept[i] += 1

    # Each item should be kept with probability k / n; allow 5 standard errors.
    p = k / n
    tolerance = 5 * (p * (1 - p) / trials) ** 0.5
    for i, count in enumerate(kept):
        assert count / trials == pytest.approx(p, abs=tolerance), f"item {i}"


def test_all_items_are_kept_until_the_reservoir_is_full() -> None:
    reservoir = sorted_reservoir(5)
    for i in (3, 1, 2):
        reservoir.append(i)
    assert reservoir.reservoir == [1, 2, 3]
    for i in (5, 4):
        reservoir.append(i)
    assert reservoir.reservoir == [1, 2, 3, 4, 5]
