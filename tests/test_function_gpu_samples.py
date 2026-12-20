"""Function summaries must not add their GPU sample weights to the source."""

from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics


def test_function_gpu_weights_are_local_to_each_summary() -> None:
    stats = ScaleneStatistics()
    fn = Filename("predict")
    first, second = Filename("first.py"), Filename("second.py")
    for file, line, weight in [(first, 5, 1.0), (first, 6, 3.0), (second, 7, 2.0)]:
        stats.function_map[file][LineNumber(line)] = fn
        stats.gpu_stats.gpu_samples[file][line] = weight / 2
        stats.gpu_stats.n_gpu_samples[file][line] = weight

    # Re-render the same file, then a different file with a same-named function.
    for file, expected in [(first, 4.0), (first, 4.0), (second, 2.0)]:
        gpu = stats.build_function_stats(file).gpu_stats
        assert gpu.gpu_samples[fn][1] == expected / 2
        assert gpu.n_gpu_samples[fn][1] == expected

    assert fn not in stats.gpu_stats.n_gpu_samples
