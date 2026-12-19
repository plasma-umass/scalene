from scalene import scalene_json

import pytest

from typing import Any, List

# See tests/test_runningstats.py: hypothesis is installed best-effort in CI
# because it can't be built for free-threaded CPython 3.13.
pytest.importorskip("hypothesis")

from hypothesis import given  # noqa: E402
from hypothesis.strategies import floats, lists  # noqa: E402


class TestScaleneJSON:
    # Define strategies for the input variables
    size_in_mb = floats(min_value=0.0, allow_nan=False, allow_infinity=False)
    time_in_ms = floats(min_value=0.0, allow_nan=False, allow_infinity=False)
    max_footprint = floats(min_value=0.0, allow_nan=False, allow_infinity=False)
    samples = lists(
        elements=floats(min_value=0.0, allow_nan=False, allow_infinity=False),
        min_size=0,
    )

    @given(size_in_mb)
    def test_memory_consumed_str(self, size_in_mb: int) -> None:
        formatted = scalene_json.ScaleneJSON().memory_consumed_str(size_in_mb)
        assert isinstance(formatted, str)
        if size_in_mb < 1024:
            assert formatted.endswith("MB")
        elif size_in_mb < 1024 * 1024:
            assert formatted.endswith("GB")
        else:
            assert formatted.endswith("TB")

    @given(time_in_ms)
    def test_time_consumed_str(self, time_in_ms: int) -> None:
        formatted = scalene_json.ScaleneJSON().time_consumed_str(time_in_ms)
        assert isinstance(formatted, str)
        if time_in_ms < 1000:
            assert formatted.endswith("ms")
        elif time_in_ms < 60 * 1000:
            assert formatted.endswith("s")
        elif time_in_ms < 60 * 60 * 1000:
            assert formatted.endswith("s")
        else:
            assert formatted.endswith("s")
            assert not formatted.startswith("0")

    @pytest.mark.parametrize(
        ("time_in_ms", "expected"),
        [
            (12.345, "12.345ms"),
            (12_345, "12.345s"),
            (59_999.6, "1m:0.000s"),
            (111_000, "1m:51.000s"),
            (3_599_999.6, "1h:0m:0.000s"),
            (5_515_125, "1h:31m:55.125s"),
        ],
    )
    def test_time_consumed_str_components(
        self, time_in_ms: float, expected: str
    ) -> None:
        assert scalene_json.ScaleneJSON.time_consumed_str(time_in_ms) == expected

    @given(samples, max_footprint)
    def test_compress_samples(self, samples: List[Any], max_footprint: int) -> None:
        compressed = scalene_json.ScaleneJSON().compress_samples(samples, max_footprint)
        assert isinstance(compressed, list)
        assert all(isinstance(x, float) for x in compressed)
