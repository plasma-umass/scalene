"""Regression tests for per-line utilization across worker processes."""

from pathlib import Path

import pytest

from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics


@pytest.mark.parametrize("metric", ["cpu_utilization", "core_utilization"])
def test_merge_stats_combines_utilization_by_line(tmp_path: Path, metric: str) -> None:
    filename = Filename("worker.py")
    shared, parent_only, child_only = LineNumber(10), LineNumber(20), LineNumber(30)
    parent = ScaleneStatistics()
    child = ScaleneStatistics()

    parent_lines = getattr(parent.cpu_stats, metric)[filename]
    parent_lines[shared].push(1.0)
    parent_lines[parent_only].push(0.75)
    child_lines = getattr(child.cpu_stats, metric)[filename]
    child_lines[shared].push(0.25)
    child_lines[shared].push(0.25)
    child_lines[child_only].push(0.5)

    child.output_stats(101, tmp_path)
    parent.merge_stats(tmp_path)

    merged = getattr(parent.cpu_stats, metric)[filename]
    assert merged[shared].size() == 3
    assert merged[shared].mean() == pytest.approx(0.5)
    assert merged[shared].peak() == 1.0
    assert merged[parent_only].mean() == 0.75
    assert merged[child_only].mean() == 0.5
