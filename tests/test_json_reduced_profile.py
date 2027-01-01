"""Regression test for ScaleneJSON.output_profiles(reduced_profile=True).

When generating JSON with ``reduced_profile=True``, ``output_profiles`` is
supposed to omit lines with no profiling activity. Previously it copied
``profile_line``, deleted only ``line`` and ``lineno``, and checked
``any(profile_line_copy.values())``. Because ``start_region_line``,
``end_region_line``, ``start_outermost_loop``, and ``end_outermost_loop`` are
always positive integers (>= 1) for every line (and ``start_function_line`` /
``end_function_line`` / ``is_coroutine`` are static metadata), the check was
always True and zero-activity lines were never filtered out.
"""

from pathlib import Path

from scalene.scalene_json import ScaleneJSON
from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics


def _make_sample_file_and_stats(tmp_path: Path) -> tuple[Filename, ScaleneStatistics]:
    src = tmp_path / "sample.py"
    src.write_text(
        "\n".join(
            [
                "x = 1",  # line 1: inactive module-level line
                "def foo():",  # line 2: inactive function header
                "    y = 2",  # line 3: inactive inside function
                "    for i in range(10):",  # line 4: inactive loop header
                "        z = i * 2",  # line 5: active CPU line
                "    return z",  # line 6: inactive inside function
                "async def bar():",  # line 7: inactive coroutine header
                "    return 0",  # line 8: inactive inside coroutine
                "",
            ]
        ),
        encoding="utf-8",
    )
    fname = Filename(str(src))
    stats = ScaleneStatistics()
    stats.elapsed_time = 1.0
    stats.cpu_stats.total_cpu_samples = 10.0
    stats.cpu_stats.cpu_samples[fname] = 10.0
    stats.cpu_stats.cpu_samples_python[fname][LineNumber(5)] = 10.0
    stats.cpu_stats.cpu_utilization[fname][LineNumber(5)].push(1.0)
    stats.function_map[fname][LineNumber(7)] = Filename("bar")
    stats.function_map[fname][LineNumber(8)] = Filename("bar")
    stats.async_stats.is_coroutine["bar"] = True
    return fname, stats


def test_json_reduced_profile_filters_zero_activity_lines(tmp_path: Path) -> None:
    fname, stats = _make_sample_file_and_stats(tmp_path)
    j = ScaleneJSON()
    result = j.output_profiles(
        fname,
        stats,
        0,
        lambda f, l: True,
        tmp_path,
        fname,
        Filename(str(tmp_path)),
        [],
        profile_memory=False,
        reduced_profile=True,
    )
    assert result
    lines = result["files"][fname]["lines"]
    linenos = [entry["lineno"] for entry in lines]
    assert linenos == [5]


def test_json_reduced_profile_keeps_memory_only_lines(tmp_path: Path) -> None:
    fname, stats = _make_sample_file_and_stats(tmp_path)
    # Add memory activity on line 3 in addition to CPU activity on line 5.
    stats.memory_stats.total_memory_malloc_samples = 10.0
    stats.memory_stats.memory_malloc_samples[fname][LineNumber(3)] = 10.0
    stats.memory_stats.memory_malloc_count[fname][LineNumber(3)] = 1
    stats.memory_stats.memory_aggregate_footprint[fname][LineNumber(3)] = 10.0
    stats.memory_stats.memory_max_footprint[fname][LineNumber(3)] = 10.0

    j = ScaleneJSON()
    result = j.output_profiles(
        fname,
        stats,
        0,
        lambda f, l: True,
        tmp_path,
        fname,
        Filename(str(tmp_path)),
        [],
        profile_memory=True,
        reduced_profile=True,
    )
    lines = result["files"][fname]["lines"]
    linenos = [entry["lineno"] for entry in lines]
    assert linenos == [3, 5]


def test_json_full_profile_retains_all_lines(tmp_path: Path) -> None:
    fname, stats = _make_sample_file_and_stats(tmp_path)
    j = ScaleneJSON()
    result = j.output_profiles(
        fname,
        stats,
        0,
        lambda f, l: True,
        tmp_path,
        fname,
        Filename(str(tmp_path)),
        [],
        profile_memory=False,
        reduced_profile=False,
    )
    lines = result["files"][fname]["lines"]
    linenos = [entry["lineno"] for entry in lines]
    assert linenos == [1, 2, 3, 4, 5, 6, 7, 8]
