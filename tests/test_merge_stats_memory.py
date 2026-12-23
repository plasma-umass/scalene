"""Memory, leak and task-name statistics of child processes survive
merge_stats (#1180, #1181).

Child processes (forked multiprocessing workers, Python subprocesses,
pytest-xdist workers) pickle their statistics with output_stats; the parent
folds them in with merge_stats.  These fields used to be pickled but never
merged.
"""

from pathlib import Path

import pytest

from scalene.scalene_leak_analysis import ScaleneLeakAnalysis
from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics

F = Filename("w.py")
L = LineNumber(10)


def process(allocs: int, python_share: float) -> ScaleneStatistics:
    """Line 10 allocated 5 MB `allocs` times."""
    s = ScaleneStatistics()
    m = s.memory_stats
    m.memory_malloc_count[F][L] = allocs
    m.memory_aggregate_footprint[F][L] = 5.0 * allocs
    m.allocation_velocity = (5.0 * allocs, 5.0 * allocs)
    m.max_footprint = 5.0 * allocs
    m.max_footprint_python_fraction = python_share
    s.async_stats.async_task_names[F][L].add(f"task-{allocs}")
    return s


def merged(parent: ScaleneStatistics, *children: ScaleneStatistics, tmp: Path) -> ScaleneStatistics:
    for i, child in enumerate(children):
        child.output_stats(100 + i, tmp)
    parent.merge_stats(tmp)
    return parent


def test_average_memory_per_line(tmp_path: Path) -> None:
    m = merged(process(10, 0.25), process(30, 0.75), tmp=tmp_path).memory_stats
    assert m.memory_malloc_count[F][L] == 40
    assert m.memory_aggregate_footprint[F][L] / m.memory_malloc_count[F][L] == 5.0


def test_allocation_velocity_adds_up(tmp_path: Path) -> None:
    m = merged(process(10, 0.25), process(30, 0.75), tmp=tmp_path).memory_stats
    assert m.allocation_velocity == (200.0, 200.0)


@pytest.mark.parametrize("child_has_peak", [True, False])
def test_python_share_follows_the_peak(tmp_path: Path, child_has_peak: bool) -> None:
    parent = process(10 if child_has_peak else 30, 0.25)
    child = process(30 if child_has_peak else 10, 0.75)
    m = merged(parent, child, tmp=tmp_path).memory_stats
    assert m.max_footprint == 150.0
    assert m.max_footprint_python_fraction == (0.75 if child_has_peak else 0.25)


def test_task_names_are_combined(tmp_path: Path) -> None:
    s = merged(process(10, 0.25), process(30, 0.75), tmp=tmp_path)
    assert s.async_stats.async_task_names[F][L] == {"task-10", "task-30"}


def test_leak_seen_only_in_a_child_is_reported(tmp_path: Path) -> None:
    child = ScaleneStatistics()
    child.memory_stats.leak_score[F][LineNumber(3)] = (40, 0)
    s = merged(ScaleneStatistics(), child, tmp=tmp_path)
    assert ScaleneLeakAnalysis.compute_leaks(100.0, s, {LineNumber(3): 10.0}, F) == [
        (3, pytest.approx(41 / 42), 10.0)
    ]


def test_leak_scores_keep_the_most_likely_process(tmp_path: Path) -> None:
    # Eight workers that each show too little evidence of a leak don't add
    # up to one: their frees at exit go unrecorded.
    workers = []
    for _ in range(8):
        w = ScaleneStatistics()
        w.memory_stats.leak_score[F][LineNumber(3)] = (10, 0)
        workers.append(w)
    s = merged(ScaleneStatistics(), *workers, tmp=tmp_path)
    assert s.memory_stats.leak_score[F][LineNumber(3)] == (10, 0)
    assert ScaleneLeakAnalysis.compute_leaks(100.0, s, {LineNumber(3): 1.0}, F) == []

    parent = ScaleneStatistics()
    parent.memory_stats.leak_score[F][LineNumber(3)] = (5, 4)
    leaky = ScaleneStatistics()
    leaky.memory_stats.leak_score[F][LineNumber(3)] = (40, 0)
    (tmp_path / "b").mkdir()
    s = merged(parent, leaky, tmp=tmp_path / "b")
    assert s.memory_stats.leak_score[F][LineNumber(3)] == (40, 0)
