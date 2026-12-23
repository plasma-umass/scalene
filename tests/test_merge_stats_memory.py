"""Regression tests for memory statistics and task names across worker processes."""

from pathlib import Path

import pytest

from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics

FILENAME = Filename("worker.py")
SHARED, CHILD_ONLY = LineNumber(10), LineNumber(20)


def _merge_child(
    tmp_path: Path, parent: ScaleneStatistics, child: ScaleneStatistics
) -> None:
    child.output_stats(101, tmp_path)
    parent.merge_stats(tmp_path)


def test_merge_stats_combines_average_memory_by_line(tmp_path: Path) -> None:
    """10 allocations of 5 MB in the parent and 30 in the child average 5 MB."""
    parent, child = ScaleneStatistics(), ScaleneStatistics()
    parent.memory_stats.memory_malloc_count[FILENAME][SHARED] = 10
    parent.memory_stats.memory_aggregate_footprint[FILENAME][SHARED] = 50.0
    child.memory_stats.memory_malloc_count[FILENAME][SHARED] = 30
    child.memory_stats.memory_aggregate_footprint[FILENAME][SHARED] = 150.0
    child.memory_stats.memory_malloc_count[FILENAME][CHILD_ONLY] = 2
    child.memory_stats.memory_aggregate_footprint[FILENAME][CHILD_ONLY] = 8.0

    _merge_child(tmp_path, parent, child)

    merged = parent.memory_stats
    for lineno, average in ((SHARED, 5.0), (CHILD_ONLY, 4.0)):
        total = merged.memory_aggregate_footprint[FILENAME][lineno]
        count = merged.memory_malloc_count[FILENAME][lineno]
        assert total / count == pytest.approx(average)


def test_merge_stats_combines_growth(tmp_path: Path) -> None:
    parent, child = ScaleneStatistics(), ScaleneStatistics()
    parent.memory_stats.allocation_velocity = (5.0, 50.0)
    child.memory_stats.allocation_velocity = (95.0, 150.0)

    _merge_child(tmp_path, parent, child)

    assert parent.memory_stats.allocation_velocity == (100.0, 200.0)


@pytest.mark.parametrize(("child_peak", "expected"), [(400.0, 0.75), (50.0, 0.25)])
def test_merge_stats_python_fraction_follows_the_peak(
    tmp_path: Path, child_peak: float, expected: float
) -> None:
    parent, child = ScaleneStatistics(), ScaleneStatistics()
    parent.memory_stats.max_footprint = 100.0
    parent.memory_stats.max_footprint_python_fraction = 0.25
    child.memory_stats.max_footprint = child_peak
    child.memory_stats.max_footprint_python_fraction = 0.75

    _merge_child(tmp_path, parent, child)

    assert parent.memory_stats.max_footprint_python_fraction == expected


def test_merge_stats_combines_task_names_by_line(tmp_path: Path) -> None:
    parent, child = ScaleneStatistics(), ScaleneStatistics()
    parent.async_stats.async_task_names[FILENAME][SHARED].add("producer")
    child.async_stats.async_task_names[FILENAME][SHARED].add("consumer")
    child.async_stats.async_task_names[FILENAME][CHILD_ONLY].add("worker")

    _merge_child(tmp_path, parent, child)

    merged = parent.async_stats.async_task_names[FILENAME]
    assert merged == {SHARED: {"producer", "consumer"}, CHILD_ONLY: {"worker"}}
