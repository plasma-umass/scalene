"""find_regions and its siblings treat async code like the same code without async."""

import re
import textwrap

import pytest

from scalene.scalene_analysis import ScaleneAnalysis

ASYNC_SOURCE = textwrap.dedent("""\
    async def total(items):
        result = 0
        async for item in items:
            result += item
        return result


    class Client:
        name = "client"

        async def fetch(self, session):
            async with session as s:
                data = await s.read()
            return data
    """)


def test_find_regions_async() -> None:
    regions = ScaleneAnalysis.find_regions(ASYNC_SOURCE)
    assert regions[2] == (1, 5)  # body of the async function
    assert regions[4] == (3, 4)  # body of the async for loop
    assert regions[9] == (8, 14)  # body of the class
    assert regions[13] == (11, 14)  # body of the async method


@pytest.mark.parametrize(
    "finder",
    [
        ScaleneAnalysis.find_regions,
        ScaleneAnalysis.find_functions,
        ScaleneAnalysis.find_outermost_loop,
    ],
)
def test_async_code_has_the_regions_of_sync_code(finder) -> None:
    sync_source = re.sub(r"\b(async|await) ", "", ASYNC_SOURCE)
    assert finder(ASYNC_SOURCE) == finder(sync_source)
