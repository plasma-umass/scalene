import pickle
import random
from typing import Any, List

import pytest

from scalene.scalene_config import MEMORY_FOOTPRINT_RESERVOIR_SIZE
from scalene.scalene_json import ScaleneJSON
from scalene.scalene_statistics import ScaleneStatistics
from scalene.timeline_reservoir import highest_per_slice, timeline_reservoir

MS = 1_000_000


def fill(points: List[Any], k: int = 60) -> timeline_reservoir:
    r = timeline_reservoir(k)
    for p in points:
        r.append(p)
    return r


def churn(n: int, seed: int = 0) -> List[Any]:
    rng = random.Random(seed)
    return [(i * MS // 10, rng.uniform(10, 20)) for i in range(n)]


def lows_and_highs(r: timeline_reservoir) -> Any:
    return r.slice_length, {
        i: (s[0][1], s[1][1]) for i, s in sorted(r.slices.items())
    }


@pytest.mark.parametrize("n", [0, 1, 2, 59, 60, 61, 1_000, 50_000])
def test_bounded_sorted_and_real(n: int) -> None:
    points = churn(n)
    kept = fill(points).reservoir
    assert len(kept) <= 60
    assert len(kept) == len(fill(points))
    assert [p[0] for p in kept] == sorted(p[0] for p in kept)
    assert set(kept) <= set(points)
    if points:
        assert kept[-1] == points[-1]


def test_keeps_few_spread_out_points() -> None:
    points = [(i * 1_000 * MS, i) for i in range(20)]
    assert fill(points).reservoir == points


@pytest.mark.parametrize("where", [0, 1, 12_345, 49_999])
def test_keeps_a_single_event_peak_and_trough(where: int) -> None:
    points = churn(50_000)
    points[where] = (points[where][0], 400.0)
    assert max(p[1] for p in fill(points).reservoir) == 400.0
    points[where] = (points[where][0], 0.0)
    assert min(p[1] for p in fill(points).reservoir) == 0.0


def test_quiet_phase_between_busy_ones_is_kept() -> None:
    """A slow rise (24 events) between two bursts of 20,000."""
    points = [(i * MS // 20, 10.0 + i % 2) for i in range(20_000)]
    rise = [((1_000 + 100 * i) * MS, 10.0 * i) for i in range(1, 25)]
    end = rise[-1][0]
    points += rise
    points += [(end + i * MS // 20, 10.0 + i % 2) for i in range(1, 20_000)]
    kept = fill(points, MEMORY_FOOTPRINT_RESERVOIR_SIZE).reservoir
    assert set(rise) <= set(kept)


def test_last_value_of_each_slice_is_kept() -> None:
    """After a burst, the level held through a pause must be the right one."""
    r = timeline_reservoir(60)
    for start in range(0, 10):
        t = start * 1_000 * MS
        for i, v in enumerate([50, 90, 10, 60]):
            r.append((t + i, v))
    ends = [p for p in r.reservoir if p[0] % (1_000 * MS) == 3]
    assert [p[1] for p in ends] == [60] * 10


def test_equal_times_keep_the_last_value_last() -> None:
    r = fill([(5, 50), (5, 90), (5, 10), (5, 60)])
    assert r.reservoir[-1] == (5, 60)


def test_merge_matches_a_single_reservoir() -> None:
    points = churn(20_000)
    whole = fill(points)
    parent, child = fill(points[::2]), fill(points[1::2])
    parent += pickle.loads(pickle.dumps(child))
    assert lows_and_highs(parent) == lows_and_highs(whole)
    assert parent.reservoir[-1] == whole.reservoir[-1]


def test_order_does_not_matter() -> None:
    points = churn(20_000)
    shuffled = points[:]
    random.Random(1).shuffle(shuffled)
    assert lows_and_highs(fill(shuffled)) == lows_and_highs(fill(points))


def test_merging_does_not_change_the_other_reservoir() -> None:
    a, b = fill(churn(100, 1)), fill(churn(5_000, 2))
    before = b.reservoir
    a += b
    for p in churn(5_000, 3):
        a.append(p)
    assert b.reservoir == before


def test_negative_times_terminate() -> None:
    r = fill([(t * MS, t) for t in range(-500, 500)], k=6)
    assert len(r) <= 6


def test_json_keeps_every_point_of_the_reservoir() -> None:
    """compress_samples() must not thin out what the reservoir kept."""
    r = ScaleneStatistics().memory_stats.memory_footprint_samples
    for p in churn(50_000):
        r.append(p)
    kept = r.reservoir
    assert len(kept) > 100
    assert ScaleneJSON().compress_samples(kept, 20.0) == kept


def test_highest_per_slice() -> None:
    assert highest_per_slice([], 4) == []
    assert highest_per_slice([(7, 1), (7, 3)], 4) == [3]
    # One spike shows, wherever it is.
    points = [(i, 1) for i in range(1_000)]
    points[501] = (501, 9)
    assert highest_per_slice(points, 9) == [1, 1, 1, 1, 9, 1, 1, 1, 1]
    # A pause holds the level it started at, not the peak before it.
    assert highest_per_slice([(0, 5), (1, 9), (2, 4), (100, 1)], 5) == [9, 4, 4, 4, 4]
