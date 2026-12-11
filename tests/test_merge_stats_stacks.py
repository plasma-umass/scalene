"""Regression tests for merging per-stack statistics across subprocesses."""

from pathlib import Path

import pytest

from scalene.scalene_statistics import (
    Filename,
    LineNumber,
    ScaleneStatistics,
    StackFrame,
    StackStats,
)


def test_merge_stats_accumulates_duplicate_stacks(tmp_path: Path) -> None:
    """merge_stats() must sum StackStats when processes share a call stack."""
    shared_stack = (
        StackFrame(
            filename=Filename("worker.py"),
            function_name="compute",
            line_number=LineNumber(10),
        ),
    )
    child_only_stack = (
        StackFrame(
            filename=Filename("worker.py"),
            function_name="helper",
            line_number=LineNumber(20),
        ),
    )

    parent = ScaleneStatistics()
    parent.stacks[shared_stack] = StackStats(2, 0.25, 0.05, 0.30)

    child1 = ScaleneStatistics()
    child1.stacks[shared_stack] = StackStats(3, 0.50, 0.10, 0.60)
    child1.stacks[child_only_stack] = StackStats(1, 0.10, 0.02, 0.12)
    child1.output_stats(101, tmp_path)

    child2 = ScaleneStatistics()
    child2.stacks[shared_stack] = StackStats(4, 0.75, 0.15, 0.90)
    child2.output_stats(102, tmp_path)

    parent.merge_stats(tmp_path)

    merged_shared = parent.stacks[shared_stack]
    assert merged_shared.count == 9
    assert merged_shared.python_time == pytest.approx(1.50)
    assert merged_shared.c_time == pytest.approx(0.30)
    assert merged_shared.cpu_samples == pytest.approx(1.80)

    merged_child_only = parent.stacks[child_only_stack]
    assert merged_child_only.count == 1
    assert merged_child_only.python_time == pytest.approx(0.10)
    assert merged_child_only.c_time == pytest.approx(0.02)
    assert merged_child_only.cpu_samples == pytest.approx(0.12)
